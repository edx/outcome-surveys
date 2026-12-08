"""
Toggles for outcome_surveys.
"""
from edx_toggles.toggles import WaffleFlag

# .. toggle_name: enterprise.retirement_receivers_v2
# .. toggle_implementation: WaffleFlag
# .. toggle_default: False
# .. toggle_description: When on, learner retirement (USER_RETIRE_LMS_CRITICAL) deletes the learner's follow-up
#   events, survey responses and the answers only those responses used; import_survey_data locks the answers it links
#   and deletes answers no response uses any more. This is the same flag edx-enterprise and learner-pathway-progress
#   define as the kill switch for the enterprise learner retirement changes, so one flag turns all of them on or off.
#   Turn it on with "Everyone: Yes": import_survey_data has no request, so it sees the flag as on only when it is on for
#   everyone, while the receiver runs in the retirement API request.
# .. toggle_use_cases: temporary
# .. toggle_creation_date: 2026-12-01
# .. toggle_target_removal_date: 2027-03-01
RETIREMENT_RECEIVERS_V2_FLAG = WaffleFlag('enterprise.retirement_receivers_v2', module_name=__name__)
