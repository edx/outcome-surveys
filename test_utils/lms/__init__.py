"""
Stand-ins for the LMS models outcome_surveys reads, at their LMS import paths.

``test_settings`` puts this directory on ``sys.path`` and installs the two apps, so ``optional_lms_import`` finds
them in tests the way it finds the real models in the LMS. They have only the fields outcome_surveys uses, and no
migrations: the test database creates their tables directly.
"""
