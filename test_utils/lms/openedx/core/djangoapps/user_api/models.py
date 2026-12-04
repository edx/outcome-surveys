"""
Stand-ins for the LMS retirement models.
"""
from django.contrib.auth import get_user_model
from django.db import models


class RetirementState(models.Model):
    """
    A step of the retirement pipeline, such as ``PENDING`` or ``COMPLETE``.

    .. no_pii: Test stand-in; a state name.
    """

    state_name = models.CharField(max_length=30, unique=True)

    class Meta:
        app_label = 'user_api'


class UserRetirementRequest(models.Model):
    """
    Created when a learner asks to be retired; kept after the retirement finishes.

    .. no_pii: Test stand-in; a user id.
    """

    user = models.OneToOneField(get_user_model(), on_delete=models.CASCADE)

    class Meta:
        app_label = 'user_api'


class UserRetirementStatus(models.Model):
    """
    Where a learner's retirement is in the pipeline; deleted when the retirement is cleaned up.

    .. no_pii: Test stand-in; a user id and a state.
    """

    user = models.OneToOneField(get_user_model(), on_delete=models.CASCADE)
    current_state = models.ForeignKey(RetirementState, on_delete=models.CASCADE)

    class Meta:
        app_label = 'user_api'
