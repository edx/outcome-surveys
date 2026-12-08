"""
Learner retirement for outcome surveys (ENT-12476, tech spec EE-9, Privacy Q2).

Privacy requires a retired learner's survey data to be deleted, not kept with an id. That data is:

* ``LearnerCourseEvent`` rows, matched on the learner's ``user_id``. Their ``data`` holds the event properties.
* ``CourseReflection`` and ``CourseGoal`` survey responses, matched on ``lms_enrollment_id``: the ids of the
  learner's LMS course enrollments. The LMS keeps a retired learner's enrollment rows.

Multiple-choice answers are ``MultiChoiceResponse`` rows shared by all responses that chose the same answer. An
"Other" answer stores the learner's own text there too. So after the responses are deleted, the answer rows they used
that no other response uses any more are deleted as well; rows other responses still use are kept.
``MultiChoiceResponse.save_answers`` creates them again when needed. The links are read from the model metadata, so a
many-to-many field added later is covered. Answers are locked by id, in id order, before they are deleted, and
``save_answers`` locks the answers it links the same way, so the two neither race nor deadlock.

Before a row is deleted, its free text (and the event ``data``) is blanked: the data warehouse replicates deletes as
soft deletes and keeps a row's last values (tech spec rule R1).

The receiver is behind the ``enterprise.retirement_receivers_v2`` waffle flag, the kill switch shared with
edx-enterprise and learner-pathway-progress.

Retirement keeps the learner's ``auth_user`` row, so the paths that create survey data skip retired learners
(``is_user_retired`` and ``retired_user_ids_among``), or they would add the deleted rows back.
"""
from django.db import transaction

from outcome_surveys.models import CourseGoal, CourseReflection, LearnerCourseEvent, MultiChoiceResponse
from outcome_surveys.utils import optional_lms_import

CourseEnrollment = optional_lms_import('common.djangoapps.student.models', 'CourseEnrollment')
UserRetirementRequest = optional_lms_import('openedx.core.djangoapps.user_api.models', 'UserRetirementRequest')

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
