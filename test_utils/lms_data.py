"""
Rows for the LMS stand-in models in ``test_utils/lms``.
"""
from django.apps import apps
from django.contrib.auth import get_user_model


def _user(user_id):
    return get_user_model().objects.get_or_create(id=user_id, defaults={'username': f'user{user_id}'})[0]


def enroll(enrollment_id, user_id):
    """
    Create the enrollment ``enrollment_id`` of user ``user_id``.
    """
    apps.get_model('student', 'CourseEnrollment').objects.create(
        id=enrollment_id, user=_user(user_id), course_id='course-v1:edX+DemoX+Demo_Course',
    )


def request_retirement(user_id, state=None):
    """
    Create a retirement request for user ``user_id``, with a retirement status in ``state`` unless it is ``None``.
    """
    user = _user(user_id)
    apps.get_model('user_api', 'UserRetirementRequest').objects.create(user=user)
    if state is not None:
        current_state = apps.get_model('user_api', 'RetirementState').objects.get_or_create(state_name=state)[0]
        apps.get_model('user_api', 'UserRetirementStatus').objects.create(user=user, current_state=current_state)
