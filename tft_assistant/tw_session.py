"""Read only the standalone client's lobby transition markers; retain no log text."""
import os
from pathlib import Path
import re


_TRANSITION = re.compile(
    rb'^\[([0-9.:-]+)\]\[ *\d+\]TFT: \[(?:Standalone|Client)\] '
    rb'TFTLobbySubsystem(?:_\d+)?: Entering LobbyState\[ETFTLobbyState::(\w+)\]$'
)
_NON_GAME = {'EndOfGameInterstitial', 'EndOfGameSummary', 'Frontend', 'SoloMode', 'Matchmaking'}


class SessionTracker:
    def __init__(self, path=None):
        self.path = Path(path) if path else Path(os.environ['LOCALAPPDATA']) / 'TFT/Saved/Logs/TFT.log'
        self.offset = 0
        self.file_id = None
        self.phase = None
        self.match = None
        # Increments only when a genuinely new match is confirmed (not on log gaps/recovery).
        self.match_epoch = 0

    @property
    def paused(self):
        return self.phase in _NON_GAME

    def poll(self):
        try:
            with self.path.open('rb') as stream:
                stat = os.fstat(stream.fileno())
                if self.file_id != stat.st_ino or stat.st_size < self.offset:
                    # Mid-match log rotation/truncation is a continuity gap, not proof of a new match:
                    # keep the active match/phase and resume reading future appended lines from EOF.
                    if self.match is not None:
                        self.file_id = stat.st_ino
                        self.offset = stat.st_size
                        stream.seek(self.offset)
                    else:
                        self.offset = 0
                        self.phase = self.match = None
                        self.file_id = stat.st_ino
                stream.seek(self.offset)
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
                    if phase == 'InGame':
                        if self.phase != phase and self.match is None:
                            self.match = stamp
                            self.match_epoch += 1
                    else:
                        self.match = None
                    self.phase = phase
        except OSError:
            # Transient log read failure while in a match must not clear the active match epoch.
            if self.match is None:
                self.file_id = self.phase = self.match = None
        return self.phase
