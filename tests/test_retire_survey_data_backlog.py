"""
Tests for the ``retire_survey_data_backlog`` management command.
"""
from unittest import TestCase
from unittest.mock import patch

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from outcome_surveys import retirement
from outcome_surveys.constants import SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE
from outcome_surveys.models import CourseGoal, CourseReflection, LearnerCourseEvent
from test_utils.lms_data import enroll, request_retirement

COMMAND = 'retire_survey_data_backlog'
LOGGER = 'outcome_surveys.management.commands.retire_survey_data_backlog'

FINISHED = 10           # retired; status row already cleaned up
COMPLETE = 11           # retired; status COMPLETE, not cleaned up yet
COOLING_OFF = 12        # PENDING: can still cancel
COOLING_OFF_EVENTS_ONLY = 16  # PENDING too, so the two skipped counts differ (2 and 1)
ERRORED = 13            # retirement not finished
RETIRED_NO_DATA = 14
ACTIVE = 15


def _event(user_id):
    LearnerCourseEvent.objects.create(
        user_id=user_id, course_id='course-v1:edX+DemoX+Demo_Course', data={'COURSE_TITLE': 'Demo'},
        follow_up_date=timezone.now().date(), event_type=SEGMENT_LEARNER_PASSED_COURSE_FIRST_TIME_EVENT_TYPE,
    )


def _reflection(lms_enrollment_id):
    CourseReflection.objects.create(
        survey_id=1, survey_response_id=lms_enrollment_id, lms_enrollment_id=lms_enrollment_id,
        course_experience='Too long',
    )


def _goal(lms_enrollment_id):
    CourseGoal.objects.create(
        survey_id=2, survey_response_id=lms_enrollment_id, lms_enrollment_id=lms_enrollment_id,
        online_learning_goal='Get promoted',
    )


@pytest.mark.django_db
class TestRetireSurveyDataBacklog(TestCase):
    """
    Tests for the ``retire_survey_data_backlog`` command.
    """

    def setUp(self):
        super().setUp()
        for user_id, state in (
            (FINISHED, None), (COMPLETE, 'COMPLETE'), (COOLING_OFF, 'PENDING'), (COOLING_OFF_EVENTS_ONLY, 'PENDING'),
            (ERRORED, 'ERRORED'), (RETIRED_NO_DATA, None),
        ):
            request_retirement(user_id, state)
        for enrollment_id, user_id in ((110, FINISHED), (111, COMPLETE), (112, COOLING_OFF), (115, ACTIVE)):
            enroll(enrollment_id, user_id)
        _event(FINISHED)
        _reflection(110)
        _goal(111)
        _event(COOLING_OFF)
        _reflection(112)
        _event(COOLING_OFF_EVENTS_ONLY)
        _event(ERRORED)
        _event(ACTIVE)
        _goal(115)
        _reflection(999)  # an enrollment that is not found

    @staticmethod
    def _data(user_id, enrollment_id=None):
        return {
            'events': LearnerCourseEvent.objects.filter(user_id=user_id).count(),
            'responses': (CourseReflection.objects.filter(lms_enrollment_id=enrollment_id).count()
                          + CourseGoal.objects.filter(lms_enrollment_id=enrollment_id).count()),
        }

    def test_dry_run_by_default(self):
        with self.assertLogs(LOGGER, level='INFO') as logs:
            call_command(COMMAND)

        assert self._data(FINISHED, 110) == {'events': 1, 'responses': 1}
        assert self._data(COMPLETE, 111) == {'events': 0, 'responses': 1}
        assert logs.records[-1].getMessage() == (
            '[Retire Survey Data Backlog] Dry run: would remove the survey data of 2 retired learners: '
            "{'learner_course_events': 1, 'course_reflections': 1, 'course_goals': 1}; skipped 2 learners with "
            'survey data in the retirement cooling-off period (handled by the receiver) and 1 with another '
            'unfinished retirement (if above 0, run again once those retirements finish)'
        )

    def test_commit_removes_only_finished_retirements(self):
        with self.assertLogs(LOGGER, level='INFO') as logs:
            call_command(COMMAND, '--commit', '--sleep', '0')

        assert self._data(FINISHED, 110) == {'events': 0, 'responses': 0}
        assert self._data(COMPLETE, 111) == {'events': 0, 'responses': 0}
        # Not finished: learners who can still cancel, and an errored retirement.
        assert self._data(COOLING_OFF, 112) == {'events': 1, 'responses': 1}
        assert self._data(COOLING_OFF_EVENTS_ONLY) == {'events': 1, 'responses': 0}
        assert self._data(ERRORED) == {'events': 1, 'responses': 0}
        assert self._data(ACTIVE, 115) == {'events': 1, 'responses': 1}
        assert CourseReflection.objects.filter(lms_enrollment_id=999).exists()
        assert logs.records[-1].getMessage().startswith(
            '[Retire Survey Data Backlog] Removed the survey data of 2 retired learners: '
            "{'learner_course_events': 1, 'course_reflections': 1, 'course_goals': 1, 'answers': 0}; "
            'skipped 2 learners with survey data in the retirement cooling-off period (handled by the receiver) '
            'and 1 with another '
        )

    def test_second_run_finds_nothing(self):
        call_command(COMMAND, '--commit', '--sleep', '0')

        with self.assertLogs(LOGGER, level='INFO') as logs:
            call_command(COMMAND, '--commit', '--sleep', '0')

        message = logs.records[-1].getMessage()
        assert 'survey data of 0 retired learners: {}; skipped 2 learners' in message
        assert 'and 1 with another unfinished retirement' in message

    @patch('outcome_surveys.management.commands.retire_survey_data_backlog.time.sleep')
    def test_sleeps_between_batches(self, mock_sleep):
        call_command(COMMAND, '--commit', '--batch-size', '1', '--sleep', '2')

        assert self._data(FINISHED, 110) == {'events': 0, 'responses': 0}
        mock_sleep.assert_called_once_with(2.0)  # two learners in batches of one

    def test_rejects_invalid_options_before_removing_anything(self):
        for args, message in (
            (['--batch-size', '0'], '--batch-size must be at least 1.'),
            (['--sleep', '-1'], '--sleep must be a finite number of seconds, 0 or more.'),
            (['--sleep', 'nan'], '--sleep must be a finite number of seconds, 0 or more.'),
            (['--sleep', 'inf'], '--sleep must be a finite number of seconds, 0 or more.'),
        ):
            with pytest.raises(CommandError, match=message):
                call_command(COMMAND, '--commit', *args)

        assert self._data(FINISHED, 110) == {'events': 1, 'responses': 1}

    def test_requires_the_lms(self):
        with patch.object(retirement, 'UserRetirementRequest', None):
            with pytest.raises(CommandError, match='run this command in the LMS'):
                call_command(COMMAND, '--commit')

    def test_reads_only_the_data_of_learners_who_asked_to_be_retired(self):
        _goal(110)  # a second response on the same enrollment is listed once

        with patch.object(retirement, 'LOOKUP_CHUNK_SIZE', 2):  # several chunks of users and enrollments
            owners = retirement.survey_data_owners(retirement.retirement_request_user_ids())

        assert owners == {
            FINISHED: [110], COMPLETE: [111], COOLING_OFF: [112], COOLING_OFF_EVENTS_ONLY: [], ERRORED: [],
        }

    def test_outside_the_lms_no_retirement_states(self):
        with patch.object(retirement, 'UserRetirementRequest', None), \
                patch.object(retirement, 'CourseEnrollment', None):
            assert not retirement.retirement_states([FINISHED])
            assert retirement.survey_data_owners([FINISHED, COOLING_OFF, ERRORED, ACTIVE]) == {
                FINISHED: [], COOLING_OFF: [], ERRORED: [], ACTIVE: [],
            }
