# Libre Card Sorter
# Copyright (C) 2026 Tim Leonard, All Rights Reserved

import time
from threading import Lock

import Utils.Network as Network

# Recent rates are averaged over this many cards, so they follow changes in speed (e.g. foil checks).
RECENT_CARD_COUNT = 10

# Seconds of run time between the samples of every stat that graph them over the run.
SAMPLE_INTERVAL = 5.0

# The parts of a card's cycle, in order.
CYCLE_PHASES = ["Load", "Return", "Capture", "Identify", "Foil Check", "Feed", "Deliver"]

# What happened to one card as it was sorted.
class CardStats:
    def __init__(self):
        self.cycle_duration = 0.0
        self.phase_durations = {}
        self.identified = False
        self.card_id = None
        self.name = None
        # The image match wasn't confident enough, so it was tried again on images taken without the LEDs' glare.
        self.needed_glare_removal = False
        # The image match wasn't confident enough, even without glare, so the title was read instead (whether or not that found the card).
        self.needed_ocr = False
        # The image match's confidence, for cards it identified on its own.
        self.match_confidence = None
        self.flipped = False
        self.foil_checked = False
        self.is_foil = False
        # In USD, at the card's finish.
        self.value = 0.0
        # Webcam images sent from the sorter over the network, including the foil check's.
        self.image_transfer_bytes = 0
        self.feed_attempts = 1
        self.nip_clears = 0

# Diagnostic stats for a workflow run, owned by the UI so they can be read while the executor's thread (and the card
# identifier's preview loading threads) add to them.
class SortingStats:
    def __init__(self):
        self.__lock = Lock()
        self.__revision = 0
        self.reset()

    def reset(self):
        with self.__lock:
            self.__cards = []
            self.__stuck_cards = 0
            # Cache name -> [hits, misses].
            self.__cache_lookups = {}
            self.__run_state_durations = {}
            self.__run_state = None
            self.__run_state_time = time.monotonic()
            # Downloads are counted for the whole app, so only those since the run started are shown.
            self.__start_downloaded_bytes = Network.get_downloaded_bytes()
            self.__start_failed_downloads = Network.get_failed_download_count()
            # (run time, {stat name: number}).
            self.__samples = []
            self.__revision += 1

    def add_card(self, card_stats):
        with self.__lock:
            self.__cards.append(card_stats)
            self.__revision += 1

    def add_stuck_card(self):
        with self.__lock:
            self.__stuck_cards += 1
            self.__revision += 1

    def add_cache_lookup(self, cache_name, hit):
        with self.__lock:
            lookups = self.__cache_lookups.setdefault(cache_name, [0, 0])
            lookups[0 if hit else 1] += 1
            self.__revision += 1

    # Called regularly with the executor's run state's name (None when there's no run), to total the time spent in each.
    def track_run_state(self, run_state):
        with self.__lock:
            now = time.monotonic()
            if (self.__run_state != None):
                self.__run_state_durations[self.__run_state] = self.__run_state_durations.get(self.__run_state, 0.0) + now - self.__run_state_time
            self.__run_state = run_state
            self.__run_state_time = now

    # Records every stat's number, at most once per SAMPLE_INTERVAL and only during a run.
    def sample(self, numbers):
        with self.__lock:
            if (self.__run_state == None):
                return
            run_time = self.__get_run_time()
            if (len(self.__samples) > 0 and run_time < self.__samples[-1][0] + SAMPLE_INTERVAL):
                return
            self.__samples.append((run_time, numbers))

    def get_samples(self):
        with self.__lock:
            return self.__samples.copy()

    # Changes whenever the stats do (other than the time spent in each run state), so they're only redrawn when needed.
    def get_revision(self):
        with self.__lock:
            return self.__revision

    def get_cards(self):
        with self.__lock:
            return self.__cards.copy()

    def get_stuck_card_count(self):
        with self.__lock:
            return self.__stuck_cards

    def get_cache_lookups(self):
        with self.__lock:
            lookups = {}
            for name, counts in self.__cache_lookups.items():
                lookups[name] = counts.copy()
            return lookups

    def get_run_state_durations(self):
        with self.__lock:
            return self.__run_state_durations.copy()

    def get_downloaded_bytes(self):
        return Network.get_downloaded_bytes() - self.__start_downloaded_bytes

    def get_failed_download_count(self):
        return Network.get_failed_download_count() - self.__start_failed_downloads

    def get_recent_cards_per_minute(self):
        with self.__lock:
            return cards_per_minute(self.__cards[-RECENT_CARD_COUNT:])

    # Seconds in any of the run's states so far.
    def __get_run_time(self):
        run_time = 0.0
        for duration in self.__run_state_durations.values():
            run_time += duration
        if (self.__run_state != None):
            run_time += time.monotonic() - self.__run_state_time
        return run_time

# Cards sorted per minute while running, from how long each card took; time spent paused isn't counted.
def cards_per_minute(cards):
    if (len(cards) == 0):
        return None
    total_duration = 0.0
    for card in cards:
        total_duration += card.cycle_duration
    return 60.0 * len(cards) / total_duration
