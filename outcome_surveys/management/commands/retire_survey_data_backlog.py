"""
Management command that deletes the survey data of learners retired before the retirement receiver was turned on.
"""
import logging
import math
import time

from django.core.management.base import BaseCommand, CommandError

from outcome_surveys import retirement

log = logging.getLogger(__name__)

LOG_PREFIX = '[Retire Survey Data Backlog]'
SKIPPED = (
    '; skipped %d learners with survey data in the retirement cooling-off period (handled by the receiver) and %d '
    'with another unfinished retirement (if above 0, run again once those retirements finish)'
)
DRY_RUN_MESSAGE = '%s Dry run: would remove the survey data of %d retired learners: %s' + SKIPPED
DONE_MESSAGE = '%s Removed the survey data of %d retired learners: %s' + SKIPPED


class Command(BaseCommand):
    """
    Delete the follow-up events and survey responses of learners who were already retired.

    The ``USER_RETIRE_LMS_CRITICAL`` receiver only handles retirements that happen after it is turned on. This command
    handles the earlier ones (tech spec EE-8, Privacy Q2). It starts from the users with a ``UserRetirementRequest`` and
    reads only their events, enrollments and responses, then removes the data of those whose retirement has finished
    (their ``UserRetirementStatus`` is gone or ``COMPLETE``) with the same ``retire_learner_survey_data`` as the
    receiver, one learner per transaction.

    Learners still in the cooling-off period, who can cancel, are left alone; the receiver handles them when their
    retirement runs. A retirement that had already passed the LMS step when the receiver was turned on, but has not
    finished yet (in progress, errored or aborted), is skipped too, and the receiver will not see it again. Both groups
    are counted separately: only the second one is a reason to run the command again once those retirements finish.
    Errored or aborted retirements stay in that count until someone retries or closes them.

    Dry run by default: it only reports how many learners and rows would be removed. Pass ``--commit`` to remove them.
    Logs only counts.

    Examples:

        ./manage.py lms retire_survey_data_backlog
        ./manage.py lms retire_survey_data_backlog --commit --batch-size 100 --sleep 1
    """
    help = 'Deletes the survey data of learners who were already retired.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true', help='Delete the data. Without it, dry run.')
        parser.add_argument('--batch-size', type=int, default=100, help='Learners handled between sleeps.')
        parser.add_argument('--sleep', type=float, default=1.0, help='Seconds to wait between batches.')

    def handle(self, *args, **options):
        batch_size = options['batch_size']
        if batch_size < 1:
            raise CommandError('--batch-size must be at least 1.')
        sleep = options['sleep']
        if not math.isfinite(sleep) or sleep < 0:
            raise CommandError('--sleep must be a finite number of seconds, 0 or more.')
        if retirement.UserRetirementRequest is None:
            raise CommandError('User retirement requests are not available; run this command in the LMS.')

        owners = retirement.survey_data_owners(retirement.retirement_request_user_ids())
        states = retirement.retirement_states(owners)
        finished = sorted(user_id for user_id, state in states.items() if state in (None, 'COMPLETE'))
        cooling_off = sum(1 for state in states.values() if state == 'PENDING')
        skipped = (cooling_off, len(states) - len(finished) - cooling_off)

        if not options['commit']:
            counts = retirement.count_survey_data({user_id: owners[user_id] for user_id in finished})
            log.info(DRY_RUN_MESSAGE, LOG_PREFIX, len(finished), counts, *skipped)
            return

        totals = {}
        for start in range(0, len(finished), batch_size):
            if start:
                time.sleep(sleep)
            for user_id in finished[start:start + batch_size]:
                for name, count in retirement.retire_learner_survey_data(user_id).items():
                    totals[name] = totals.get(name, 0) + count
        log.info(DONE_MESSAGE, LOG_PREFIX, len(finished), totals, *skipped)
