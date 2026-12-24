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
        """Resolve an empty-log uncertainty only with an unseen non-game boundary + InGame."""
        markers = self._recovery_markers
        last_boundary = -1
        chosen = None
        for idx, (stamp, phase) in enumerate(markers):
            key = (stamp, phase)
            if key in self._seen:
                continue
            if phase == 'InGame':
                if last_boundary >= 0 and stamp not in self._settled:
                    chosen = (idx, stamp)
            else:
                last_boundary = idx
        if chosen is None:
            return False
        chosen_idx, chosen_stamp = chosen
        # Ensure no unseen non-game marker after the chosen start settles it as ended.
        trailing_non_game = None
        for stamp, phase in markers[chosen_idx + 1:]:
            key = (stamp, phase)
            if key in self._seen:
                continue
            if phase == 'InGame':
                continue
            trailing_non_game = (stamp, phase)
        # Process new markers in order, but only initialize the single chosen match epoch.
        old_match = self.match
        if old_match:
            self._mark_settled(old_match)
        for idx, (stamp, phase) in enumerate(markers):
            key = (stamp, phase)
            if key in self._seen:
                continue
            self._seen.add(key)
            self._seen_order.append(key)
            if phase != 'InGame':
                if idx == chosen_idx:
                    continue
                continue
            if idx != chosen_idx:
                # Earlier unseen match starts inside the recovery buffer are superseded
                # by the chosen trusted match and must not open budgets themselves.
                if stamp != chosen_stamp:
                    self._mark_settled(stamp)
                continue
            self.match = stamp
            self.phase = 'InGame'
            self.match_epoch += 1
        if trailing_non_game is not None:
            self._mark_settled(chosen_stamp)
            self.match = None
            self.phase = trailing_non_game[1]
        self._recovery_markers = []
        self.uncertain = False
        self._uncertain_empty = False
        # Trim seen order bookkeeping.
        while len(self._seen_order) > _MAX_SEEN_MARKERS:
            old = self._seen_order.popleft()
            if old in self._seen and old != (chosen_stamp, 'InGame'):
                self._seen.discard(old)
        return True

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
                        if len(self._recovery_markers) < 1024:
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
