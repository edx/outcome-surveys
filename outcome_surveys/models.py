"""
Database models for outcome_surveys.
"""
import logging

from django.db import models, transaction
from django.db.utils import OperationalError
from jsonfield import JSONField
# from django.db import models
from model_utils.models import TimeStampedModel
from opaque_keys.edx.django.models import CourseKeyField

from outcome_surveys.constants import (
    ENROLLMENT_TYPE_B2C,
    SEGMENT_LEARNER_ACHIEVED_LEARNING_TIME_EVENT_TYPE,
    SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE,
)

LOGGER = logging.getLogger(__name__)


class LearnerCourseEvent(TimeStampedModel):
    """
    Learner Course Event model for tracking passed event sent to learners.

    .. pii: user_id links the row to a learner; data holds the event properties. Blanked, then deleted on learner
        retirement (outcome_surveys.signals.retire_learner_outcome_survey_data).
    .. pii_types: id, other
    .. pii_retirement: consumer_api
    """

    user_id = models.IntegerField()
    course_id = CourseKeyField(blank=False, null=False, max_length=255)
    data = JSONField()
    follow_up_date = models.DateField()

    EVENT_CHOICES = [
        (SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE, SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE),
        (SEGMENT_LEARNER_ACHIEVED_LEARNING_TIME_EVENT_TYPE, SEGMENT_LEARNER_ACHIEVED_LEARNING_TIME_EVENT_TYPE),
    ]
    event_type = models.CharField(
        max_length=255,
        choices=EVENT_CHOICES,
        default=SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE,
    )
    already_sent = models.BooleanField(default=False)

    class Meta:
        """
        Meta class for LearnerCourseEvent.
        """

        app_label = "outcome_surveys"
        indexes = [
            models.Index(fields=['follow_up_date']),
            models.Index(fields=['created']),
            # Learner retirement deletes a learner's events by user_id.
            models.Index(fields=['user_id'], name='outcome_surveys_lce_user_id'),
        ]

    def __str__(self):
        """
        Get a string representation of this model instance.
        """
        # TODO: return a string appropriate for the data fields
        return '<LearnerCourseEvent, ID: {}>'.format(self.id)


class MultiChoiceResponse(TimeStampedModel):
    """
    Learner's survey response for multi choice questions.

    .. pii: Usually a shared answer option, but an "Other" answer holds the learner's own text. Answers no other
        response uses are blanked, then deleted on learner retirement
        (outcome_surveys.signals.retire_learner_outcome_survey_data).
    .. pii_types: other
    .. pii_retirement: consumer_api
    """

    answer = models.TextField()

    @staticmethod
    def _log_operational_error(parent, related_field_name, user_choices):
        """
        Log a database error while storing answers, without the answer text.

        An "Other" answer is the learner's own words.
        """
        LOGGER.info(
            "[OperationalError] Parent: [%s %s], Related Field: [%s], Choices: [%d]",
            parent.__class__.__name__,
            parent.pk,
            related_field_name,
            len(user_choices),
        )

    @staticmethod
    def save_answers(parent, related_field_name, user_choices, lock_answers=False):
        """
        Store answers.

        ``lock_answers`` is the ``enterprise.retirement_receivers_v2`` flag, read once per import run by
        ``import_survey_data``. With it off, answers are stored as before. With it on, the existing answers are looked
        up first, then locked by id, in id order, the same way learner retirement locks the answers it deletes
        (``outcome_surveys.retirement.delete_unused_answers``). Both locking in id order means they cannot deadlock,
        and only the matching rows are locked (``answer`` has no index, so locking while looking up by text would lock
        its way through the table). An answer deleted between the lookup and the lock is created again; a link made
        first is seen by retirement, which then keeps the answer.
        """
        if lock_answers:
            MultiChoiceResponse._save_answers_locked(parent, related_field_name, user_choices)
            return

        answers = []
        for user_choice in user_choices:
            try:
                answer = MultiChoiceResponse.objects.filter(answer=user_choice).first()
            except OperationalError:
                MultiChoiceResponse._log_operational_error(parent, related_field_name, user_choices)
                raise
            if answer is None:
                answer = MultiChoiceResponse.objects.create(answer=user_choice)
            answers.append(answer)

        instance_related_field = getattr(parent, related_field_name)
        instance_related_field.set(answers)

    @staticmethod
    def _save_answers_locked(parent, related_field_name, user_choices):
        """
        Store answers with the found answers locked by id, in id order; see ``save_answers``.
        """
        with transaction.atomic():
            try:
                found = {
                    choice: MultiChoiceResponse.objects.filter(answer=choice).values_list('id', flat=True).first()
                    for choice in user_choices
                }
                locked = set(
                    MultiChoiceResponse.objects.select_for_update()
                    .filter(id__in=[answer_id for answer_id in found.values() if answer_id is not None])
                    .order_by('id').values_list('id', flat=True)
                )
            except OperationalError:
                MultiChoiceResponse._log_operational_error(parent, related_field_name, user_choices)
                raise

            answer_ids = []
            for choice in user_choices:
                if found[choice] not in locked:
                    found[choice] = MultiChoiceResponse.objects.create(answer=choice).id
                    locked.add(found[choice])
                answer_ids.append(found[choice])

            instance_related_field = getattr(parent, related_field_name)
            instance_related_field.set(answer_ids)

    class Meta:
        """
        Meta class for MultiChoiceResponse.
        """

        app_label = "outcome_surveys"

    def __str__(self):
        """
        Get a string representation of this model instance.
        """
        return f'<answer: {self.answer}>'


class CourseReflection(TimeStampedModel):
    """
    Learner's reflections about a Course.

    .. pii: lms_enrollment_id links the response to a learner, and the answers include free text. Blanked, then
        deleted on learner retirement (outcome_surveys.signals.retire_learner_outcome_survey_data).
    .. pii_types: id, other
    .. pii_retirement: consumer_api
    """

    survey_id = models.IntegerField()
    survey_response_id = models.BigIntegerField()
    enrollment_type = models.CharField(
        max_length=16,
        default=ENROLLMENT_TYPE_B2C,
        help_text=("Enrollment type. B2C or B2B"),
    )
    lms_enrollment_id = models.IntegerField(
        null=True,
        help_text=("Learner's LMS course enrollment id."),
    )
    # multiple choice
    online_learning_goals = models.ManyToManyField(
        MultiChoiceResponse,
        related_name="+",
        help_text=("What is your goal with online learning?")
    )
    # multiple choice
    goal_decisions = models.ManyToManyField(
        MultiChoiceResponse,
        related_name="+",
        help_text=("How did you decide on that goal?")
    )
    help_reach_goal = models.CharField(
        max_length=256,
        default="",
        help_text=("How confident are you that the learning you did in this course will help you reach your goal?")
    )
    course_rating = models.IntegerField(
        null=True,
        help_text=("How would you rate the quality of this course?")
    )
    course_experience = models.TextField(
        default="",
        help_text=("Is there anything else you'd like to add about your experience in the course?")
    )
    open_to_outreach = models.BooleanField(
        null=True,
        help_text=("Would you be open to someone from edX reaching out to learn more about your experience?")
    )

    @classmethod
    def save_response(cls, response, lock_answers=False):
        """
        Save a survey response. ``lock_answers``: see ``MultiChoiceResponse.save_answers``.
        """
        survey_response = response.copy()

        online_learning_goals = survey_response.pop("online_learning_goals") or []
        goal_decisions = survey_response.pop("goal_decisions") or []
        survey_id = survey_response.pop('survey_id')
        survey_response_id = survey_response.pop('survey_response_id')

        # None to "" conversion for char and text fields where default is set to ""
        empty_string_fields = ('help_reach_goal', 'course_experience')
        for field in empty_string_fields:
            survey_response[field] = survey_response[field] or ""

        course_reflection, __ = cls.objects.update_or_create(
            survey_id=survey_id,
            survey_response_id=survey_response_id,
            defaults=survey_response
        )

        MultiChoiceResponse.save_answers(
            course_reflection, 'online_learning_goals', online_learning_goals, lock_answers=lock_answers,
        )
        MultiChoiceResponse.save_answers(
            course_reflection, 'goal_decisions', goal_decisions, lock_answers=lock_answers,
        )

    class Meta:
        """
        Meta class for CourseReflection.
        """

        app_label = "outcome_surveys"
        unique_together = ("survey_id", "survey_response_id",)
        indexes = [
            models.Index(fields=['survey_id', 'survey_response_id']),
            models.Index(fields=['survey_response_id']),
            models.Index(fields=['lms_enrollment_id']),
        ]

    def __str__(self):
        """
        Get a string representation of this model instance.
        """
        return f'<SurveyId: [{self.survey_id}], ResponseId: [{self.survey_response_id}]>'


class CourseGoal(TimeStampedModel):
    """
    Learner's feedback about course goal.

    .. pii: lms_enrollment_id links the response to a learner, and the answers include free text. Blanked, then
        deleted on learner retirement (outcome_surveys.signals.retire_learner_outcome_survey_data).
    .. pii_types: id, other
    .. pii_retirement: consumer_api
    """

    survey_id = models.IntegerField()
    survey_response_id = models.BigIntegerField()
    enrollment_type = models.CharField(
        max_length=16,
        default=ENROLLMENT_TYPE_B2C,
        help_text=("Enrollment type. B2C or B2B"),
    )
    lms_enrollment_id = models.IntegerField(
        null=True,
        help_text=("Learner's LMS course enrollment id."),
    )
    #  common fields
    # multiple choice
    online_learning_goals = models.ManyToManyField(
        MultiChoiceResponse,
        related_name="+",
        help_text=("What is your goal with online learning?")
    )
    goal_achieved = models.BooleanField(
        null=True,
        help_text=("Did you achieve that goal?")
    )
    online_learning_goal = models.TextField(
        default="",
        help_text=("In a few words, describe your goal for online learning.")
    )
    open_to_outreach = models.BooleanField(
        null=True,
        help_text=("Would you be open to someone from edX reaching out to learn more about your experience?")
    )

    # fields for passed learners
    salary_change = models.BooleanField(
        null=True,
        help_text=("Did you experience any salary changes as a result of meeting this goal?")
    )
    job_promotion = models.BooleanField(
        null=True,
        help_text=("Did you experience a job promotion or job change as a result of meeting this goal?")
    )
    learning_experience_importance = models.CharField(
        max_length=256,
        default="",
        help_text=("How important was the learning experience you had on edX for achieving that goal?")
    )
    experience_impacted_goals = models.TextField(
        default="",
        help_text=("Is there anything else you’d like to share about how your experience on edX impacted your goals?")
    )

    # fields for failed learners
    close_to_goal = models.CharField(
        max_length=256,
        default="",
        help_text=("How close are you from achieving your goal?")
    )
    factors_influenced_timeline = models.TextField(
        default="",
        help_text=("What factors influenced the timeline for your goal?")
    )
    achieve_goal_sooner = models.TextField(
        default="",
        help_text=("Is there anything that could have gone different with your experience on edX to help you achieve your goal sooner?")  # nopep8 pylint: disable=line-too-long, superfluous-parens
    )

    @classmethod
    def save_response(cls, response, lock_answers=False):
        """
        Save a survey response. ``lock_answers``: see ``MultiChoiceResponse.save_answers``.
        """
        survey_response = response.copy()

        online_learning_goals = survey_response.pop("online_learning_goals") or []
        survey_id = survey_response.pop('survey_id')
        survey_response_id = survey_response.pop('survey_response_id')

        # None to "" conversion for char and text fields where default is set to ""
        empty_string_fields = (
            'close_to_goal',
            'achieve_goal_sooner',
            'online_learning_goal',
            'experience_impacted_goals',
            'factors_influenced_timeline',
            'learning_experience_importance',
        )
        for field in empty_string_fields:
            survey_response[field] = survey_response[field] or ""

        course_goal, __ = cls.objects.update_or_create(
            survey_id=survey_id,
            survey_response_id=survey_response_id,
            defaults=survey_response
        )

        MultiChoiceResponse.save_answers(
            course_goal, 'online_learning_goals', online_learning_goals, lock_answers=lock_answers,
        )

    class Meta:
        """
        Meta class for CourseGoal.
        """

        app_label = "outcome_surveys"
        unique_together = ("survey_id", "survey_response_id",)
        indexes = [
            models.Index(fields=['survey_id', 'survey_response_id']),
            models.Index(fields=['survey_response_id']),
            models.Index(fields=['lms_enrollment_id']),
        ]

    def __str__(self):
        """
        Get a string representation of this model instance.
        """
        return f'<SurveyId: [{self.survey_id}], ResponseId: [{self.survey_response_id}]>'


class SurveyExport(TimeStampedModel):
    """
    Survey export metadata.

    .. no_pii:
    """

    survey_id = models.IntegerField(null=False)
    last_successfull_export_at = models.DateTimeField(null=False)

    @classmethod
    def save_export_timestamp(cls, survey_id, timestamp):
        """
        Save `last_successfull_export_at` for `survey_id`.
        """
        if timestamp:
            cls.objects.update_or_create(survey_id=survey_id, defaults={"last_successfull_export_at": timestamp})

    @classmethod
    def last_successfull_export_timestamp(cls, survey_id):
        """
        Return `last_successfull_export_at` in ISO format.
        """
        try:
            return cls.objects.get(survey_id=survey_id).last_successfull_export_at.isoformat()
        except SurveyExport.DoesNotExist:
            return None

    class Meta:
        """
        Meta class for SurveyExport.
        """

        app_label = "outcome_surveys"

    def __str__(self):
        """
        Get a string representation of this model instance.
        """
        last_export_ts = self.last_successfull_export_timestamp(self.survey_id)
        return f'<SurveyId: [{self.survey_id}], LastExportAt: [{last_export_ts}]>'
