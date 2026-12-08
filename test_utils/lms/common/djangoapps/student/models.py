"""
Stand-in for the LMS ``CourseEnrollment`` model.
"""
from django.contrib.auth import get_user_model
from django.db import models


class CourseEnrollment(models.Model):
    """
    A learner's enrollment in a course.

    .. no_pii: Test stand-in; links a user id to a course id.
    """

    user = models.ForeignKey(get_user_model(), on_delete=models.CASCADE)
    course_id = models.CharField(max_length=255)

    class Meta:
        app_label = 'student'
