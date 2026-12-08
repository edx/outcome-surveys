"""
Tests for deleting a learner's outcome survey data when the learner is retired.
"""
from unittest import TestCase
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.db.models import CharField, QuerySet, TextField
from django.db.models.signals import pre_delete
from django.db.utils import OperationalError
from django.utils import timezone
from edx_django_utils.plugins.constants import PluginSignals
from edx_toggles.toggles.testutils import override_waffle_flag
from opaque_keys.edx.keys import CourseKey

from outcome_surveys import retirement, signals
from outcome_surveys.apps import OutcomeSurveysConfig
from outcome_surveys.constants import SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE
from outcome_surveys.management.commands.tests.mock_responses import MOCK_QUERY_DATA
from outcome_surveys.management.commands.tests.test_import_survey_data import mocked_get_function
from outcome_surveys.models import CourseGoal, CourseReflection, LearnerCourseEvent, MultiChoiceResponse
from outcome_surveys.retirement import (
    COURSE_GOAL_TEXT_FIELDS,
    COURSE_REFLECTION_TEXT_FIELDS,
    MULTI_CHOICE_RESPONSE_TEXT_FIELDS,
    retire_learner_survey_data,
)
from outcome_surveys.signals import (
    retire_learner_outcome_survey_data,
    schedule_course_certificate_awarded_follow_up_segment_event,
    schedule_course_passed_first_time_follow_up_segment_event,
)
from outcome_surveys.surveymonkey_client import SurveyMonkeyApiClient
from outcome_surveys.toggles import RETIREMENT_RECEIVERS_V2_FLAG
from test_utils.lms_data import enroll, request_retirement

USER_ID = 7
OTHER_USER_ID = 8
COURSE_ID = 'course-v1:edX+DemoX+Demo_Course'


def _event(user_id, **kwargs):
    """
    Create a passed-first-time follow-up event for ``user_id``, scheduled for today.
    """
    return LearnerCourseEvent.objects.create(
        user_id=user_id,
        course_id=COURSE_ID,
        data={'LMS_ENROLLMENT_ID': 101, 'COURSE_TITLE': 'Demo'},
        follow_up_date=kwargs.pop('follow_up_date', timezone.now().date()),
        event_type=SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE,
        **kwargs,
    )


def _reflection(lms_enrollment_id, response_id):
    """
    Create a course reflection response with free text and a multiple-choice answer.
    """
    reflection = CourseReflection.objects.create(
        survey_id=1, survey_response_id=response_id, lms_enrollment_id=lms_enrollment_id,
        help_reach_goal='Very confident', course_experience='My manager made me take it',
    )
    MultiChoiceResponse.save_answers(reflection, 'online_learning_goals', ['Change careers'])
    return reflection


def _goal(lms_enrollment_id, response_id):
    """
    Create a course goal response with free text and a multiple-choice answer.
    """
    goal = CourseGoal.objects.create(
        survey_id=2, survey_response_id=response_id, lms_enrollment_id=lms_enrollment_id,
        online_learning_goal='Get promoted at Acme', achieve_goal_sooner='More time off',
    )
    MultiChoiceResponse.save_answers(goal, 'online_learning_goals', ['Change careers'])
    return goal


@pytest.mark.django_db
class TestRetireLearnerSurveyData(TestCase):
    """
    Tests for the USER_RETIRE_LMS_CRITICAL receiver.
    """

    def setUp(self):
        super().setUp()
        enroll(101, USER_ID)
        enroll(102, USER_ID)
        enroll(201, OTHER_USER_ID)
        self.event = _event(USER_ID)
        self.reflection = _reflection(101, 1)
        self.goal = _goal(102, 2)
        self.other_event = _event(OTHER_USER_ID)
        self.other_reflection = _reflection(201, 3)
        self.other_goal = _goal(201, 4)

    def _send_signal(self):
        retire_learner_outcome_survey_data(
            sender=None, user=Mock(id=USER_ID), retired_username='retired__user_abc',
            retired_email='retired__user_abc@retired.invalid',
        )

    @override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=True)
    def test_deletes_the_learners_events_and_responses(self):
        with self.assertLogs('outcome_surveys.signals', level='INFO') as logs:
            self._send_signal()

        assert not LearnerCourseEvent.objects.filter(user_id=USER_ID).exists()
        assert not CourseReflection.objects.filter(pk=self.reflection.pk).exists()
        assert not CourseGoal.objects.filter(pk=self.goal.pk).exists()
        message = logs.records[-1].getMessage()
        assert message == (
            f'[Learner Retirement] Deleted outcome survey data for lms_user_id={USER_ID}: '
            "{'learner_course_events': 1, 'course_reflections': 1, 'course_goals': 1, 'answers': 0}"
        )

    @override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=True)
    def test_leaves_other_learners_and_the_shared_answer_options(self):
        self._send_signal()

        assert LearnerCourseEvent.objects.filter(pk=self.other_event.pk).exists()
        assert CourseReflection.objects.get(pk=self.other_reflection.pk).course_experience
        assert CourseGoal.objects.get(pk=self.other_goal.pk).online_learning_goal
        assert MultiChoiceResponse.objects.filter(answer='Change careers').exists()

    def test_deletes_the_learners_own_other_answers_but_keeps_shared_ones(self):
        """
        An "Other" answer stores the learner's own text as a MultiChoiceResponse, which only their responses use.
        """
        MultiChoiceResponse.save_answers(self.reflection, 'goal_decisions', ['My boss asked me', 'I need more skills'])
        MultiChoiceResponse.save_answers(self.goal, 'online_learning_goals', ['Change careers', 'Become a pilot'])
        MultiChoiceResponse.save_answers(self.other_reflection, 'goal_decisions', ['I need more skills'])

        counts = retire_learner_survey_data(USER_ID)

        assert counts['answers'] == 2
        assert not MultiChoiceResponse.objects.filter(answer__in=['My boss asked me', 'Become a pilot']).exists()
        # Still used by the other learner's responses.
        assert MultiChoiceResponse.objects.filter(answer='I need more skills').exists()
        assert MultiChoiceResponse.objects.filter(answer='Change careers').exists()

    def test_blanks_rows_before_deleting_them(self):
        """
        The data warehouse keeps a deleted row's last values, so they must be blank (tech spec R1).
        """
        deleted = []

        def capture(sender, instance, **kwargs):  # pylint: disable=unused-argument
            deleted.append(instance)

        pre_delete.connect(capture)
        self.addCleanup(pre_delete.disconnect, capture)

        retire_learner_survey_data(USER_ID)

        by_model = {type(instance): instance for instance in deleted}
        assert by_model[LearnerCourseEvent].data == {}
        assert by_model[CourseReflection].help_reach_goal == ''
        assert by_model[CourseReflection].course_experience == ''
        assert by_model[CourseGoal].online_learning_goal == ''
        assert by_model[CourseGoal].achieve_goal_sooner == ''

    def test_blanks_unused_answers_before_deleting_them(self):
        deleted = []

        def capture(sender, instance, **kwargs):  # pylint: disable=unused-argument
            deleted.append(instance)

        MultiChoiceResponse.save_answers(self.reflection, 'goal_decisions', ['My boss asked me'])
        pre_delete.connect(capture, sender=MultiChoiceResponse)
        self.addCleanup(pre_delete.disconnect, capture, sender=MultiChoiceResponse)

        retire_learner_survey_data(USER_ID)

        assert [answer.answer for answer in deleted] == ['']

    def test_locks_the_candidate_answers_before_checking_them(self):
        """
        The answers are locked before the still-used check, so a concurrent import cannot link to one in between.

        The check is a locking read too, so it sees the latest committed links whatever the isolation level.
        """
        select_for_update = QuerySet.select_for_update
        locked = []

        def spy(queryset, *args, **kwargs):
            locked.append(queryset.model)
            return select_for_update(queryset, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=spy):
            retire_learner_survey_data(USER_ID)

        links = [relation.field.remote_field.through for relation in MultiChoiceResponse._meta.related_objects]
        assert locked == [MultiChoiceResponse] + links

    def test_does_nothing_with_the_flag_off_or_missing(self):
        self._send_signal()  # no flag
        with override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=False):
            self._send_signal()

        assert LearnerCourseEvent.objects.filter(pk=self.event.pk).exists()
        assert CourseReflection.objects.get(pk=self.reflection.pk).course_experience
        assert CourseGoal.objects.filter(pk=self.goal.pk).exists()

    def test_second_run_finds_nothing(self):
        retire_learner_survey_data(USER_ID)

        assert retire_learner_survey_data(USER_ID) == {
            'learner_course_events': 0, 'course_reflections': 0, 'course_goals': 0, 'answers': 0,
        }

    def test_outside_the_lms_only_events_are_matched(self):
        with patch.object(retirement, 'CourseEnrollment', None):
            counts = retire_learner_survey_data(USER_ID)

        assert counts == {'learner_course_events': 1, 'course_reflections': 0, 'course_goals': 0, 'answers': 0}


class TestRetirementCoversEveryField(TestCase):
    """
    Guards against fields added later that retirement would not handle.
    """

    def test_every_link_to_an_answer_is_a_response_many_to_many(self):
        """
        Retirement reads the links from the model metadata, but only knows the response models.
        """
        relations = MultiChoiceResponse._meta.related_objects

        assert {(relation.related_model, relation.field.name) for relation in relations} == {
            (CourseReflection, 'online_learning_goals'),
            (CourseReflection, 'goal_decisions'),
            (CourseGoal, 'online_learning_goals'),
        }
        assert all(relation.many_to_many for relation in relations)

    def test_every_text_field_is_blanked_or_kept_on_purpose(self):
        """
        A new free-text field must be blanked before delete (tech spec R1), or listed here as not personal.
        """
        blanked = {
            LearnerCourseEvent: {'data'},
            CourseReflection: set(COURSE_REFLECTION_TEXT_FIELDS),
            CourseGoal: set(COURSE_GOAL_TEXT_FIELDS),
            MultiChoiceResponse: set(MULTI_CHOICE_RESPONSE_TEXT_FIELDS),
        }
        not_personal = {
            LearnerCourseEvent: {'course_id', 'event_type'},
            CourseReflection: {'enrollment_type'},
            CourseGoal: {'enrollment_type'},
            MultiChoiceResponse: set(),
        }
        for model, fields in blanked.items():
            text_fields = {
                field.name for field in model._meta.get_fields() if isinstance(field, (CharField, TextField))
            }
            assert text_fields == fields | not_personal[model], model.__name__


class TestRetirementReceiverWiring(TestCase):
    """
    The receiver only runs in the LMS through the plugin signals config, so check that config.
    """

    def test_receiver_is_registered_for_user_retire_lms_critical(self):
        receivers = OutcomeSurveysConfig.plugin_app[PluginSignals.CONFIG]['lms.djangoapp'][PluginSignals.RECEIVERS]
        retirement_receivers = [
            receiver for receiver in receivers
            if receiver[PluginSignals.SIGNAL_PATH]
            == 'openedx.core.djangoapps.user_api.accounts.signals.USER_RETIRE_LMS_CRITICAL'
        ]

        assert len(retirement_receivers) == 1
        receiver_name = retirement_receivers[0][PluginSignals.RECEIVER_FUNC_NAME]
        assert getattr(signals, receiver_name) is retire_learner_outcome_survey_data


@pytest.mark.django_db
class TestRetiredLearnersAreSkipped(TestCase):
    """
    Retirement keeps the user row, so survey data must not be created or sent for retired learners again.
    """

    def setUp(self):
        super().setUp()
        request_retirement(USER_ID)
        request_retirement(5000)
        enroll(1, USER_ID)
        enroll(22, OTHER_USER_ID)

    def test_nothing_to_check_means_no_one_is_retired(self):
        assert retirement.retired_user_ids_among([]) == set()
        assert not retirement.is_enrollment_of_retired_user(None)
        assert not retirement.is_enrollment_of_retired_user(999)  # an enrollment that is not found

    def test_retired_learner_gets_no_follow_up_event_from_a_passing_grade(self):
        schedule_course_passed_first_time_follow_up_segment_event(
            None, user_id=USER_ID, course_id=COURSE_ID, event_properties={'LMS_ENROLLMENT_ID': 1},
        )
        schedule_course_passed_first_time_follow_up_segment_event(
            None, user_id=OTHER_USER_ID, course_id=COURSE_ID, event_properties={'LMS_ENROLLMENT_ID': 22},
        )

        assert not LearnerCourseEvent.objects.filter(user_id=USER_ID).exists()
        assert LearnerCourseEvent.objects.filter(user_id=OTHER_USER_ID).exists()

    def test_retired_learner_gets_no_follow_up_event_from_a_certificate(self):
        course_key = CourseKey.from_string(COURSE_ID)
        with patch.object(signals, 'CourseOverview', None), patch.object(signals, 'CourseEnrollment', None), \
                patch.object(signals, '_create_follow_up_event') as create_follow_up_event:
            schedule_course_certificate_awarded_follow_up_segment_event(
                None, user=Mock(id=USER_ID), course_key=course_key, mode='verified', status='downloadable',
            )

        create_follow_up_event.assert_not_called()

    def test_import_does_not_store_responses_of_retired_learners(self):
        # Patch the client's fetch itself: its rate-limit decorator keeps state between tests.
        with patch.object(SurveyMonkeyApiClient, 'fetch_survey_responses', autospec=True,
                          side_effect=lambda client, url: mocked_get_function(url)), \
                patch('outcome_surveys.management.commands.import_survey_data.Command.delete_survey_responses'):
            with self.assertLogs('outcome_surveys.management.commands.import_survey_data', level='INFO') as logs:
                call_command('import_survey_data', '--commit')

        # The mock responses use enrollments 1 (the retired learner), 22, 333 and 4444.
        messages = [record.getMessage() for record in logs.records]
        assert any('Skipped a response of a retired learner' in message for message in messages)
        assert not any('LMSEnrollmentId: [1]' in message for message in messages)
        assert any('LMSEnrollmentId: [22]' in message for message in messages)
        assert not CourseReflection.objects.filter(lms_enrollment_id=1).exists()
        assert CourseReflection.objects.filter(lms_enrollment_id=22).exists()
        assert CourseGoal.objects.count() == 2

    @patch('outcome_surveys.management.commands.send_learning_time_achieved_segment_events.track')
    @patch('outcome_surveys.management.commands.send_learning_time_achieved_segment_events.Command'
           '.fetch_data_from_snowflake')
    def test_learning_time_event_is_not_sent_to_retired_learners(self, fetch_data, track):
        fetch_data.return_value = iter([MOCK_QUERY_DATA])

        call_command('send_learning_time_achieved_segment_events')

        sent_to = {args[0] for args, __ in track.call_args_list}
        assert 5000 not in sent_to
        assert sent_to == {row['USER_ID'] for row in MOCK_QUERY_DATA} - {5000}
        assert not LearnerCourseEvent.objects.filter(user_id=5000).exists()

    @patch('outcome_surveys.management.commands.send_follow_up_segment_events_for_passed_learners.track')
    def test_follow_up_event_is_not_sent_to_retired_learners(self, track):
        retired_event = _event(USER_ID)
        _event(OTHER_USER_ID)

        call_command('send_follow_up_segment_events_for_passed_learners')

        assert [args[0] for args, __ in track.call_args_list] == [OTHER_USER_ID]
        assert not LearnerCourseEvent.objects.get(pk=retired_event.pk).already_sent


def _empty_survey_page(client, url):  # pylint: disable=unused-argument
    """
    Stand in for a SurveyMonkey page with no new responses.
    """
    return Mock(json=lambda: {'data': [], 'links': {}})


@pytest.mark.django_db
@pytest.mark.parametrize('flag_on, commit, deleted', [
    # Flag on and --commit: the import deletes the answers no response uses.
    (True, True, True),
    # Without --commit the import only reads SurveyMonkey, so it deletes nothing either.
    (True, False, False),
    # With the flag off, the import keeps them, as before.
    (False, True, False),
])
def test_import_deletes_unused_answers_only_with_the_flag_on_and_commit(flag_on, commit, deleted):
    MultiChoiceResponse.objects.create(answer='Left by an earlier edit')
    args = ['--commit'] if commit else []
    with override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=flag_on), \
            patch.object(SurveyMonkeyApiClient, 'fetch_survey_responses', autospec=True,
                         side_effect=_empty_survey_page), \
            patch('outcome_surveys.management.commands.import_survey_data.Command.delete_survey_responses'):
        call_command('import_survey_data', *args)

    assert MultiChoiceResponse.objects.exists() is not deleted


@pytest.mark.django_db
class TestAnswersNoResponseUses(TestCase):
    """
    An answer a re-imported response replaced is no longer linked to any response, so retirement cannot find it.
    """

    def setUp(self):
        super().setUp()
        enroll(101, USER_ID)
        self.reflection = _reflection(101, 1)
        MultiChoiceResponse.save_answers(self.reflection, 'online_learning_goals', ['Change careers', 'Learn to fly'])
        _reflection(201, 2)  # another learner's response, also 'Change careers'
        # The learner edits their "Other" text, and the next import stores the response again.
        MultiChoiceResponse.save_answers(self.reflection, 'online_learning_goals', ['Change careers', 'Learn to sail'])
        MultiChoiceResponse.objects.create(answer='Left by an earlier edit')

    @staticmethod
    def _answers():
        """
        Return the text of every stored answer.
        """
        return set(MultiChoiceResponse.objects.values_list('answer', flat=True))

    def _import(self):
        """
        Run ``import_survey_data --commit`` with no new SurveyMonkey responses; return its log messages.
        """
        with patch.object(SurveyMonkeyApiClient, 'fetch_survey_responses', autospec=True,
                          side_effect=_empty_survey_page), \
                patch('outcome_surveys.management.commands.import_survey_data.Command.delete_survey_responses'), \
                self.assertLogs('outcome_surveys.management.commands.import_survey_data', level='INFO') as logs:
            call_command('import_survey_data', '--commit')
        return [record.getMessage() for record in logs.records]

    @override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=True)
    def test_import_deletes_replaced_answers_then_retirement_deletes_the_current_one(self):
        deleted = []

        def capture(sender, instance, **kwargs):  # pylint: disable=unused-argument
            deleted.append(instance.answer)

        pre_delete.connect(capture, sender=MultiChoiceResponse)
        self.addCleanup(pre_delete.disconnect, capture, sender=MultiChoiceResponse)

        messages = self._import()

        assert self._answers() == {'Change careers', 'Learn to sail'}
        assert deleted == ['', '']  # blanked before they were deleted
        assert '[IMPORT_SURVEY_DATA] Deleted 2 answers that no response uses.' in messages

        assert retire_learner_survey_data(USER_ID)['answers'] == 1
        assert self._answers() == {'Change careers'}

    def test_import_keeps_them_with_the_flag_off(self):
        messages = self._import()

        assert 'Learn to fly' in self._answers()
        assert 'Left by an earlier edit' in self._answers()
        assert not any('answers that no response uses' in message for message in messages)

    @override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=True)
    def test_import_deletes_unused_answers_in_batches(self):
        """
        One transaction per batch keeps the locks small, which matters for the first run.
        """

        with patch.object(retirement, 'LOOKUP_CHUNK_SIZE', 1), \
                patch.object(retirement, 'delete_unused_answers', wraps=retirement.delete_unused_answers) as delete:
            messages = self._import()

        assert delete.call_count == 2  # one answer per transaction
        assert '[IMPORT_SURVEY_DATA] Deleted 2 answers that no response uses.' in messages

    def test_save_answers_locks_the_answers_it_finds_by_id_in_id_order(self):
        """
        Retirement locks answers by id, in id order, too, so the two cannot deadlock.
        """
        order_by = QuerySet.order_by
        locks = []

        def spy(queryset, *fields):
            if queryset.model is MultiChoiceResponse and queryset.query.select_for_update:
                lookups = [(where.lhs.target.name, where.lookup_name) for where in queryset.query.where.children]
                locks.append((fields, lookups))
            return order_by(queryset, *fields)

        with patch.object(QuerySet, 'order_by', autospec=True, side_effect=spy):
            MultiChoiceResponse.save_answers(
                self.reflection, 'goal_decisions', ['I need more skills', 'Change careers'], lock_answers=True,
            )

        assert locks == [(('id',), [('id', 'in')])]  # one lock query, by id, ordered by id

    def test_save_answers_locks_nothing_with_the_flag_off(self):
        with patch.object(QuerySet, 'select_for_update', autospec=True) as select_for_update:
            MultiChoiceResponse.save_answers(self.reflection, 'goal_decisions', ['Change careers', 'Fresh choice'])

        select_for_update.assert_not_called()
        linked = set(self.reflection.goal_decisions.values_list('answer', flat=True))
        assert linked == {'Change careers', 'Fresh choice'}

    def test_save_answers_reuses_found_answers_and_creates_missing_ones(self):
        change_careers = MultiChoiceResponse.objects.get(answer='Change careers')
        answers_before = MultiChoiceResponse.objects.count()

        MultiChoiceResponse.save_answers(
            self.reflection, 'goal_decisions', ['Change careers', 'Fresh choice', 'Fresh choice'], lock_answers=True,
        )

        linked = dict(self.reflection.goal_decisions.values_list('answer', 'id'))
        assert linked['Change careers'] == change_careers.pk
        assert set(linked) == {'Change careers', 'Fresh choice'}
        assert MultiChoiceResponse.objects.count() == answers_before + 1  # a repeated new choice is created once

    def test_save_answers_creates_again_an_answer_deleted_before_the_lock(self):
        """
        Retirement can delete an answer between the lookup and the lock; the import then creates it again.
        """
        unused = MultiChoiceResponse.objects.create(answer='Learn to code')
        select_for_update = QuerySet.select_for_update

        def delete_then_lock(queryset, *args, **kwargs):
            MultiChoiceResponse.objects.filter(pk=unused.pk).delete()  # retirement deletes it meanwhile
            return select_for_update(queryset, *args, **kwargs)

        with patch.object(QuerySet, 'select_for_update', autospec=True, side_effect=delete_then_lock):
            MultiChoiceResponse.save_answers(self.reflection, 'goal_decisions', ['Learn to code'], lock_answers=True)

        linked = list(self.reflection.goal_decisions.values_list('id', 'answer'))
        assert len(linked) == 1
        assert linked[0][1] == 'Learn to code'
        assert linked[0][0] != unused.pk

    def _save_answers_with_a_database_error(self, failing_method, lock_answers):
        """
        Store answers while ``QuerySet.<failing_method>`` raises OperationalError; return the last log message.
        """
        with patch.object(QuerySet, failing_method, autospec=True, side_effect=OperationalError('Deadlock')), \
                self.assertLogs('outcome_surveys.models', level='INFO') as logs:
            with pytest.raises(OperationalError):
                MultiChoiceResponse.save_answers(
                    self.reflection, 'goal_decisions', ['Change careers', 'My own reason'], lock_answers=lock_answers,
                )
        return logs.records[-1].getMessage()

    def test_save_answers_logs_no_answer_text_on_database_errors(self):
        """
        A deadlock or lock timeout raises OperationalError; the log must not hold the learner's own "Other" text.
        """
        self._assert_no_answer_text(self._save_answers_with_a_database_error('select_for_update', lock_answers=True))

    def test_save_answers_logs_no_answer_text_on_database_errors_with_the_flag_off(self):
        self._assert_no_answer_text(self._save_answers_with_a_database_error('first', lock_answers=False))

    def _assert_no_answer_text(self, message):
        assert 'My own reason' not in message
        assert 'Change careers' not in message
        assert f'CourseReflection {self.reflection.pk}' in message

    def _import_with_responses(self):
        """
        Run ``import_survey_data --commit`` on the mock SurveyMonkey responses.
        """
        save_answers_locked = MultiChoiceResponse._save_answers_locked  # pylint: disable=protected-access
        with patch.object(SurveyMonkeyApiClient, 'fetch_survey_responses', autospec=True,
                          side_effect=lambda client, url: mocked_get_function(url)), \
                patch('outcome_surveys.management.commands.import_survey_data.Command.delete_survey_responses'), \
                patch.object(RETIREMENT_RECEIVERS_V2_FLAG, 'is_enabled',
                             wraps=RETIREMENT_RECEIVERS_V2_FLAG.is_enabled) as is_enabled, \
                patch.object(MultiChoiceResponse, '_save_answers_locked', wraps=save_answers_locked) as locked:
            call_command('import_survey_data', '--commit')
        assert is_enabled.call_count == 1  # once per run, not once per response
        return locked

    @override_waffle_flag(RETIREMENT_RECEIVERS_V2_FLAG, active=True)
    def test_import_locks_answers_with_the_flag_on(self):
        assert self._import_with_responses().called

    def test_import_locks_no_answers_with_the_flag_off(self):
        assert not self._import_with_responses().called
        assert CourseReflection.objects.exists()
