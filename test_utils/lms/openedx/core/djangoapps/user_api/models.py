"""
Stand-in for the LMS retirement request model.
"""
from django.contrib.auth import get_user_model
from django.db import models


class UserRetirementRequest(models.Model):
    """
    Created when a learner asks to be retired; kept after the retirement finishes.

    .. no_pii: Test stand-in; a user id.
    """

    user = models.OneToOneField(get_user_model(), on_delete=models.CASCADE)

    class Meta:
        app_label = 'user_api'
