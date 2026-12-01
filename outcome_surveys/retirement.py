"""
Learner retirement for outcome surveys (ENT-12476, tech spec EE-8, Privacy Q2).

Privacy requires a retired learner's survey data to be deleted, not kept with an id. That data is:

* ``LearnerCourseEvent`` rows, matched on the learner's ``user_id``. Their ``data`` holds the event properties.
* ``CourseReflection`` and ``CourseGoal`` survey responses, matched on ``lms_enrollment_id``: the ids of the
  learner's LMS course enrollments. The LMS keeps a retired learner's enrollment rows.

Multiple-choice answers are ``MultiChoiceResponse`` rows shared by all responses that chose the same answer. An
"Other" answer stores the learner's own text there too. So after the responses are deleted, the answer rows they used
that no other response uses any more are deleted as well; rows other responses still use are kept.
``MultiChoiceResponse.save_answers`` creates them again when needed. The links are read from the model metadata, so a
many-to-many field added later is covered. An answer a re-imported response replaced (such as a changed "Other" text)
is no longer linked to any response, so retirement cannot find it; ``import_survey_data`` deletes those
(``delete_all_unused_answers``). Answers are locked by id, in id order, before they are deleted, and ``save_answers``
locks the answers it links the same way, so the two neither race nor deadlock.

Before a row is deleted, its free text (and the event ``data``) is blanked: the data warehouse replicates deletes as
soft deletes and keeps a row's last values (tech spec rule R1).

The receiver is behind the ``enterprise.retirement_receivers_v2`` waffle flag, the kill switch shared with
edx-enterprise and learner-pathway-progress.

Retirement keeps the learner's ``auth_user`` row, so the paths that create survey data skip retired learners
(``is_user_retired`` and ``retired_user_ids_among``), or they would add the deleted rows back.

Learners retired before the receiver was turned on are handled by the ``retire_survey_data_backlog`` command
(``retirement_request_user_ids``, ``survey_data_owners`` and ``retirement_states``).
"""
import logging

from django.db import transaction

from outcome_surveys.models import CourseGoal, CourseReflection, LearnerCourseEvent, MultiChoiceResponse
from outcome_surveys.utils import optional_lms_import

log = logging.getLogger(__name__)

CourseEnrollment = optional_lms_import('common.djangoapps.student.models', 'CourseEnrollment')
UserRetirementRequest = optional_lms_import('openedx.core.djangoapps.user_api.models', 'UserRetirementRequest')
UserRetirementStatus = optional_lms_import('openedx.core.djangoapps.user_api.models', 'UserRetirementStatus')

# Ids per query when the backlog command looks up events, enrollments and retirement states, and answers per
# transaction when unused answers are deleted.
LOOKUP_CHUNK_SIZE = 1000

# Free-text and answer fields blanked before a response is deleted.
COURSE_REFLECTION_TEXT_FIELDS = ('help_reach_goal', 'course_experience')
COURSE_GOAL_TEXT_FIELDS = (
    'online_learning_goal',
    'learning_experience_importance',
    'experience_impacted_goals',
    'close_to_goal',
    'factors_influenced_timeline',
    'achieve_goal_sooner',
)

MULTI_CHOICE_RESPONSE_TEXT_FIELDS = ('answer',)


def warn_if_retirement_models_missing():
    """
    Log a warning when the LMS is installed but its retirement models could not be imported.

    Without them, retired learners are not skipped when survey data is created or sent, which would otherwise go
    unnoticed (``retire_survey_data_backlog`` refuses to run). Outside the LMS, as in this package's tests, nothing is
    logged.
    """
    if CourseEnrollment is not None and UserRetirementRequest is None:
        log.warning(
            '[OUTCOME SURVEYS] The LMS user retirement models could not be imported, so retired learners are not '
            'skipped when survey data is created or sent.'
        )


warn_if_retirement_models_missing()


def retired_user_ids_among(user_ids):
    """
    Return the set of the given user ids that belong to users who asked to be retired.

    Includes learners still in the cooling-off period, which is right for not creating or sending data. Outside the
    LMS (no ``UserRetirementRequest``), returns an empty set.
    """
    user_ids = set(user_ids)
    if UserRetirementRequest is None or not user_ids:
        return set()
    return set(UserRetirementRequest.objects.filter(user_id__in=user_ids).values_list('user_id', flat=True))


def is_user_retired(user_id):
    """
    Return whether the user asked to be retired.
    """
    return user_id in retired_user_ids_among([user_id])


def is_enrollment_of_retired_user(lms_enrollment_id):
    """
    Return whether the LMS course enrollment belongs to a user who asked to be retired.
    """
    if lms_enrollment_id is None or CourseEnrollment is None:
        return False
    user_id = CourseEnrollment.objects.filter(id=lms_enrollment_id).values_list('user_id', flat=True).first()
    return user_id is not None and is_user_retired(user_id)


def _learner_enrollment_ids(user_id):
    """
    Return the ids of the learner's LMS course enrollments, or an empty list outside the LMS.
    """
    if CourseEnrollment is None:
        return []
    return list(CourseEnrollment.objects.filter(user_id=user_id).values_list('id', flat=True))


def _blank_and_delete(model, rows, text_fields):
    """
    Blank ``text_fields`` of ``rows``, then delete them. Returns the number of ``model`` rows deleted.
    """
    rows.update(**{field: '' for field in text_fields})
    return rows.delete()[1].get(model._meta.label, 0)


def _answer_relations():
    """
    Return the relations that link a response model to its ``MultiChoiceResponse`` answers.

    Read from the model metadata, so a field added later is covered. They are all many-to-many fields of
    ``CourseReflection`` and ``CourseGoal``; a test fails if that stops being true.
    """
    return MultiChoiceResponse._meta.related_objects


def _answer_ids(responses_by_model):
    """
    Return the ids of the ``MultiChoiceResponse`` answers linked to the given responses, by model.
    """
    ids = set()
    for relation in _answer_relations():
        ids.update(responses_by_model[relation.related_model].values_list(relation.field.name, flat=True))
    ids.discard(None)
    return ids


def _answer_ids_still_used(answer_ids):
    """
    Return those of ``answer_ids`` that any response still links to.

    A locking read, so it sees the latest committed links whatever the database's isolation level (under REPEATABLE
    READ a plain read would see the transaction's earlier snapshot).
    """
    used = set()
    for relation in _answer_relations():
        column = f'{relation.field.m2m_reverse_field_name()}_id'
        used.update(
            relation.field.remote_field.through.objects.select_for_update().filter(**{f'{column}__in': answer_ids})
            .values_list(column, flat=True)
        )
    return used


def unused_answer_ids():
    """
    Return the ids of the ``MultiChoiceResponse`` answers that no response links to.

    An answer is left like this when a re-imported response replaced it, for example a changed "Other" text.
    """
    unused = MultiChoiceResponse.objects.order_by()
    for relation in _answer_relations():
        column = f'{relation.field.m2m_reverse_field_name()}_id'
        unused = unused.exclude(id__in=relation.field.remote_field.through.objects.values(column))
    return set(unused.values_list('id', flat=True))


def delete_unused_answers(answer_ids):
    """
    Blank, then delete, those of ``answer_ids`` that no response links to. Returns the number of answers deleted.

    The answers are locked by id, in id order, before the check, and ``MultiChoiceResponse.save_answers`` locks the
    answers it links the same way, so a response cannot be linked to one between the check and the delete (which would
    silently drop that link), and the two cannot deadlock. A link made first is seen by the check (MySQL's READ
    COMMITTED); an import that finds an answer this deletes waits for the delete, then creates the answer again.
    """
    with transaction.atomic():
        candidates = set(
            MultiChoiceResponse.objects.select_for_update().filter(id__in=answer_ids).order_by('id')
            .values_list('id', flat=True)
        )
        unused = MultiChoiceResponse.objects.filter(id__in=candidates - _answer_ids_still_used(candidates))
        return _blank_and_delete(MultiChoiceResponse, unused, MULTI_CHOICE_RESPONSE_TEXT_FIELDS)


def delete_all_unused_answers():
    """
    Blank, then delete, every answer that no response links to, ``LOOKUP_CHUNK_SIZE`` answers per transaction.

    Returns the number of answers deleted. Batches keep each transaction, and the locks it holds, small, which matters
    for the first run, when answers left unlinked by all earlier edits are deleted.
    """
    return sum(delete_unused_answers(chunk) for chunk in _chunks(sorted(unused_answer_ids())))


def retire_learner_survey_data(user_id):
    """
    Blank, then delete, the learner's follow-up events and survey responses.

    Safe to call more than once: a second call finds nothing.

    Returns:
        A dict of the number of rows deleted per table. It holds no personal data, so it can be logged.
    """
    with transaction.atomic():
        enrollment_ids = _learner_enrollment_ids(user_id)
        events = LearnerCourseEvent.objects.filter(user_id=user_id)
        events.update(data={})
        events_deleted = events.delete()[0]
        responses = {
            model: model.objects.filter(lms_enrollment_id__in=enrollment_ids)
            for model in (CourseReflection, CourseGoal)
        }
        answer_ids = _answer_ids(responses)
        reflections_deleted = _blank_and_delete(
            CourseReflection, responses[CourseReflection], COURSE_REFLECTION_TEXT_FIELDS,
        )
        goals_deleted = _blank_and_delete(CourseGoal, responses[CourseGoal], COURSE_GOAL_TEXT_FIELDS)
        # Answers only these responses used, such as the learner's own "Other" text.
        answers_deleted = delete_unused_answers(answer_ids)
    return {
        'learner_course_events': events_deleted,
        'course_reflections': reflections_deleted,
        'course_goals': goals_deleted,
        'answers': answers_deleted,
    }


def _chunks(ids):
    ids = list(ids)
    for start in range(0, len(ids), LOOKUP_CHUNK_SIZE):
        yield ids[start:start + LOOKUP_CHUNK_SIZE]


def retirement_request_user_ids():
    """
    Return the ids of all users who asked to be retired. Only call this in the LMS.
    """
    return list(UserRetirementRequest.objects.order_by('user_id').values_list('user_id', flat=True))


def survey_data_owners(user_ids):
    """
    Return ``{user_id: [lms_enrollment_id, ...]}`` for those of ``user_ids`` who have survey data.

    Reads only these users' events, enrollments and responses, ``LOOKUP_CHUNK_SIZE`` users at a time. A learner with
    only follow-up events maps to an empty list. Outside the LMS, only events are found.
    """
    owners = {}
    for chunk in _chunks(user_ids):
        events = LearnerCourseEvent.objects.filter(user_id__in=chunk).order_by()
        for user_id in events.values_list('user_id', flat=True).distinct():
            owners.setdefault(user_id, set())
        if CourseEnrollment is None:
            continue
        enrollment_owners = dict(CourseEnrollment.objects.filter(user_id__in=chunk).values_list('id', 'user_id'))
        for enrollment_chunk in _chunks(enrollment_owners):
            for model in (CourseReflection, CourseGoal):
                responses = model.objects.filter(lms_enrollment_id__in=enrollment_chunk).order_by()
                for enrollment_id in responses.values_list('lms_enrollment_id', flat=True).distinct():
                    owners.setdefault(enrollment_owners[enrollment_id], set()).add(enrollment_id)
    return {user_id: sorted(enrollment_ids) for user_id, enrollment_ids in owners.items()}


def retirement_states(user_ids):
    """
    Return ``{user_id: state}`` for those of the given users who asked to be retired.

    ``state`` is the name of the retirement's current ``UserRetirementStatus`` state, or ``None`` when the status row
    is gone: edx-platform deletes it once the retirement is complete and cleaned up. Cancelling a ``PENDING``
    retirement deletes the ``UserRetirementRequest`` too (edx-platform's ``remove_pending_retirement_request``), so a
    learner who cancelled is not returned. Outside the LMS, returns an empty dict.
    """
    if UserRetirementRequest is None:
        return {}
    states = {}
    for chunk in _chunks(user_ids):
        requested = set(UserRetirementRequest.objects.filter(user_id__in=chunk).values_list('user_id', flat=True))
        current = dict(
            UserRetirementStatus.objects.filter(user_id__in=requested)
            .values_list('user_id', 'current_state__state_name')
        )
        states.update({user_id: current.get(user_id) for user_id in requested})
    return states


def count_survey_data(owners):
    """
    Return the number of rows per table that ``retire_learner_survey_data`` would delete for ``owners``.

    ``owners`` maps user ids to their enrollment ids with responses, as ``survey_data_owners`` returns them. Answers
    are not counted: whether one is deleted depends on whether other responses still use it at that time.
    """
    enrollment_ids = [enrollment_id for ids in owners.values() for enrollment_id in ids]
    counts = {'learner_course_events': 0, 'course_reflections': 0, 'course_goals': 0}
    for chunk in _chunks(owners):
        counts['learner_course_events'] += LearnerCourseEvent.objects.filter(user_id__in=chunk).count()
    for chunk in _chunks(enrollment_ids):
        counts['course_reflections'] += CourseReflection.objects.filter(lms_enrollment_id__in=chunk).count()
        counts['course_goals'] += CourseGoal.objects.filter(lms_enrollment_id__in=chunk).count()
    return counts
