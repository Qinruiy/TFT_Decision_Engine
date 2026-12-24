"""Read only the standalone client's lobby transition markers; retain no log text."""
from collections import deque
import os
from pathlib import Path
import re


_TRANSITION = re.compile(
    rb'^\[([0-9.:-]+)\]\[ *\d+\]TFT: \[(?:Standalone|Client)\] '
    rb'TFTLobbySubsystem(?:_\d+)?: Entering LobbyState\[ETFTLobbyState::(\w+)\]$'
)
_NON_GAME = {'EndOfGameInterstitial', 'EndOfGameSummary', 'Frontend', 'SoloMode', 'Matchmaking'}
_MAX_SEEN_MARKERS = 512
_MAX_SETTLED = 256
_MAX_RECOVERY_MARKERS = 1024


class SessionTracker:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(os.environ['LOCALAPPDATA']) / 'TFT/Saved/Logs/TFT.log'
        self.offset = 0
        self.file_id = None
        self.phase = None
        self.match = None
        # Increments only when a genuinely new, unsettled match start is confirmed.
        self.match_epoch = 0
        self.uncertain = False
        self._uncertain_empty = False
        self._recovery_markers = []
        self._seen = set()
        self._seen_order = deque()
        self._settled = set()
        self._settled_order = deque()

    @property
    def paused(self):
        # Unavailable/indeterminate/empty logs must pause cloud sending and invalidate old responses.
        return bool(self.uncertain or self.phase in _NON_GAME)

    def _remember(self, key):
        if key in self._seen:
            return False
        self._seen.add(key)
        self._seen_order.append(key)
        while len(self._seen_order) > _MAX_SEEN_MARKERS:
            old = self._seen_order.popleft()
            self._seen.discard(old)
        return True

    def _mark_settled(self, stamp):
        if not stamp or stamp in self._settled:
            return
        self._settled.add(stamp)
        self._settled_order.append(stamp)
        while len(self._settled_order) > _MAX_SETTLED:
            old = self._settled_order.popleft()
            self._settled.discard(old)

    def _apply_marker(self, stamp, phase):
        """Apply a transition marker; return True only when a genuinely new marker was observed."""
        key = (stamp, phase)
        if not self._remember(key):
            # Replayed marker from a rotated/truncated log. A settled match must never
            # be resurrected into a fresh budget epoch; an active same-match phase can
            # be restored only when it is still the current match and not settled.
            if phase == 'InGame' and stamp == self.match and stamp not in self._settled:
                if self.phase != 'InGame':
                    self.phase = 'InGame'
            return False
        if phase == 'InGame':
            if stamp in self._settled:
                return False
            if self.phase == 'InGame' and self.match is not None:
                # Same in-progress match: a rotated/rewritten start marker must not
                # begin another budget epoch.
                self.phase = 'InGame'
                return True
            if self.match is not None and self.match != stamp:
                self._mark_settled(self.match)
            if self.match is None or self.match != stamp:
                self.match = stamp
                self.match_epoch += 1
            self.phase = 'InGame'
            return True
        # Any non-game phase settles the currently active match stamp.
        if self.match is not None:
            self._mark_settled(self.match)
        self.match = None
        self.phase = phase
        return True

    def _resolve_empty_recovery(self):
        """Resolve empty-log uncertainty only with an explicit _NON_GAME boundary + InGame.

        Selection and seen-bookkeeping are deliberately separated: a replayed InGame with
        the same timestamp as an earlier buffer/seen entry must still be selectable, and
        seen is only updated after the new-match switch has been confirmed.
        """
        markers = list(self._recovery_markers)
        last_boundary = None
        chosen_idx = None
        chosen_stamp = None
        for idx, (stamp, phase) in enumerate(markers):
            if phase in _NON_GAME:
                # Only explicit non-game phases are trusted boundaries; unknown phases
                # are ignored and never treated as a boundary.
                last_boundary = idx
                chosen_idx = None
                chosen_stamp = None
            elif (phase == 'InGame' and last_boundary is not None
                  and stamp not in self._settled and stamp != self.match):
                # Same stamp as the currently active match is its own history replay,
                # not a new-match basis. A different unseen/settled-safe stamp is a
                # valid new match even if its (stamp, phase) was already buffered/seen.
                chosen_idx = idx
                chosen_stamp = stamp
        if chosen_idx is None:
            return False
        old_match = self.match
        if old_match and old_match != chosen_stamp:
            self._mark_settled(old_match)
        # Superseded unseen match starts in the buffer must not open budgets later.
        for idx, (stamp, phase) in enumerate(markers):
            if idx == chosen_idx or phase != 'InGame':
                continue
            if stamp != chosen_stamp:
                self._mark_settled(stamp)
        confirmed = False
        try:
            self.match = chosen_stamp
            self.phase = 'InGame'
            self.match_epoch += 1
            confirmed = True
        finally:
            if confirmed:
                # Record the whole recovery buffer into seen only after the switch succeeded.
                for stamp, phase in markers:
                    self._remember((stamp, phase))
                self._recovery_markers = []
                self.uncertain = False
                self._uncertain_empty = False
        return confirmed

    def poll(self):
        try:
            with self.path.open('rb') as stream:
                stat = os.fstat(stream.fileno())
                if self.file_id != stat.st_ino or stat.st_size < self.offset:
                    # File rotation/truncation is not proof of a new match. Re-read from the
                    # beginning with marker-identity/settled-match dedupe so old history
                    # cannot resurrect a settled match while new markers are still detected.
                    self.file_id = stat.st_ino
                    self.offset = 0
                if stat.st_size == 0:
                    # An empty/just-truncated file cannot confirm the current match;
                    # keep uncertain until a genuinely new marker is observed.
                    self.uncertain = True
                    self._uncertain_empty = True
                    return self.phase
                stream.seek(self.offset)
                new_event = False
                recovering = self._uncertain_empty
                for line in stream:
                    if not line.endswith(b'\n'):
                        break  # Retry an incomplete marker on the next tick.
                    self.offset += len(line)
                    if b'Entering LobbyState[' not in line:
                        continue
                    event = _TRANSITION.match(line.rstrip())
                    if not event:
                        continue
                    stamp, phase = (part.decode('ascii') for part in event.groups())
                    if recovering:
                        # Sliding window: retain the newest markers instead of dropping
                        # new events once the buffer is full.
                        if len(self._recovery_markers) >= _MAX_RECOVERY_MARKERS:
                            del self._recovery_markers[0]
                        self._recovery_markers.append((stamp, phase))
                        continue
                    if self._apply_marker(stamp, phase):
                        new_event = True
                if recovering:
                    if not self._resolve_empty_recovery():
                        self.uncertain = True
                        self._uncertain_empty = True
                else:
                    # Readable non-empty log resolves a transient I/O uncertainty.
                    self.uncertain = False
        except OSError:
            # Unavailable/unreadable log after it was previously observed: pause and mark
            # state uncertain. Keep the known match/phase so recovery of the same match does
            # not reset its budget; a real new match marker after recovery increments once.
            if self.file_id is not None or self.phase is not None or self.match is not None:
                self.uncertain = True
        return self.phase
