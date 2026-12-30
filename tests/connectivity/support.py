"""Shared helper for connectivity tests."""
import functools


def known_gap(gap_id, why):
    """The test asserts the WANTED result, which V1 does not deliver yet.

    Only a failed assertion confirms the gap. Any other error still fails the run, so a broken
    fixture cannot look like a confirmed gap. When the gap is closed the test fails and asks for
    this marker to be removed.
    """
    def decorate(test):
        @functools.wraps(test)
        def wrapper(self, *args, **kwargs):
            try:
                test(self, *args, **kwargs)
            except self.failureException as exc:
                print(f'\nKNOWN GAP CONFIRMED [{gap_id}] {test.__name__}: {why} | {str(exc).splitlines()[0][:200]}')
                return
            self.fail(f'{gap_id} now works: remove the known_gap marker from {test.__name__}.')
        return wrapper
    return decorate
