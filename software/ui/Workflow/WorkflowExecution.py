# Libre Card Sorter
# Copyright (C) 2026 Tim Leonard, All Rights Reserved

import io
import sys
import time
from enum import Enum
from PIL import Image
from threading import Thread, Lock
from Workflow.Workflows import Workflow, WorkflowExecutionState
from Sorting.CardIdentification import CardIdentifier, CardIdentity, CardInfo
from Sorting.CardSorting import CardSorter, CardSorterState, CardSorterNotIdleException
from Sorting.CardSchema import CardFieldName, CardFinish
from Workflow.SortingStats import CardStats

CARD_LEFT_IN_MOVER_MESSAGE = "A card was left in the card mover after the last one was delivered."

# Defines what state the executor is currently running in.
class WorkflowExecutorRunState(Enum):
    STOPPED = 1
    RUNNING = 2
    PAUSED = 3
    BIN_FULL = 4
    COMPLETED = 5
    ERROR = 6
    CARD_STUCK = 7

class WorkflowExecutorInvalidStateException(Exception):
    pass

class WorkflowAbortedException(Exception):
    pass

# Entry in the running list of cards processed by the workflow executor.
class CardListEntry:
    def __init__(self):
        self.card_identity = None
        self.bin_index = None
        self.quantity = 0

# Running list of the cards processed, owned by the UI rather than an executor so it can outlive a workflow run.
class CardList:
    def __init__(self):
        self.__entries = []
        self.__lock = Lock()
        self.__revision = 0

    def add(self, card_identity, bin_index, quantity):
        with self.__lock:
            self.__revision += 1
            for entry in self.__entries:
                if (entry.card_identity.info.id == card_identity.info.id and entry.card_identity.is_foil == card_identity.is_foil and entry.bin_index == bin_index):
                    entry.quantity += quantity
                    return

            entry = CardListEntry()
            entry.card_identity = card_identity
            entry.bin_index = bin_index
            entry.quantity = quantity
            self.__entries.append(entry)

    # Changes whenever the list does, so it's only saved when needed.
    def get_revision(self):
        with self.__lock:
            return self.__revision

    def get_entries(self):
        with self.__lock:
            return self.__entries.copy()

    def clear(self):
        with self.__lock:
            self.__revision += 1
            self.__entries = []

# This class is responsible for driving a card sorter from the rules
# setout in a workflow. This is the main class that the UI itself interacts with.
# Execution is performed on a seperate thread to avoid blocking the UI at any point.
class WorkflowExecutor:

    def __init__(self, card_sorter, card_identifier, settings, card_list, stats):        
        self.__card_sorter = card_sorter
        self.__settings = settings
        self.__card_identifier = card_identifier
        self.__workflow_state = None
        self.__run_state = WorkflowExecutorRunState.STOPPED
        self.__is_homed = False
        self.__is_aborted = False
        self.__is_shut_down = False
        self.__was_interrupted = False
        self.__error = ""
        self.__stuck_card_message = ""
        self.__workflow = None
        self.__is_cycle_running = False
        self.__workflow_depends_on_foil = False
        self.__identifying_card = False
        self.__identifying_card_foil = False
        self.__last_card_identity = CardIdentity()
        self.__card_list = card_list
        self.__stats = stats
        self.__feed_attempts = 0
        self.__nip_clears = 0
        self.__phase_start_time = 0.0
        self.__delivering_bin_index = None
        self.__process_thread = Thread(target = self.__thread_entry, daemon = True)
        self.__process_thread.start()

    # The UI thread polls the sorter; this only waits for the state it leaves.
    def __wait_until_sorter_idle(self):
        while (True):
            if (self.__is_aborted):
                raise WorkflowAbortedException()
            state = self.__card_sorter.get_state()
            if (state == CardSorterState.IDLE):
                return
            if (not self.__card_sorter.is_connected() or state == CardSorterState.ERROR):
                raise WorkflowAbortedException()
            # Each card waits on the sorter a few dozen times, so a coarser poll adds up.
            time.sleep(0.001)

    # Starts a sorter operation once the sorter is free. The UI's periodic state poll can take the sorter between it
    # going idle and the operation being sent, so a refused operation is tried again.
    def __run_sorter_operation(self, operation, *args):
        while (True):
            self.__wait_until_sorter_idle()
            try:
                operation(*args)
                return
            except CardSorterNotIdleException:
                pass

    def __thread_entry(self):
        while (not self.__is_shut_down):
            # Set before the run state is read, so a pause seen as not mid-cycle can't have a cycle start after it.
            self.__is_cycle_running = True

            # Wait if not currently running.
            if (self.__run_state != WorkflowExecutorRunState.RUNNING):
                self.__is_cycle_running = False
                time.sleep(0.01)
                continue

            # If any bins are full then stop.
            if (self.__workflow_state.any_bins_full()):
                self.__run_state = WorkflowExecutorRunState.BIN_FULL
                self.__is_cycle_running = False
                continue

            try:
                self.__run_cycle()
            except WorkflowAbortedException:
                # Emergency stopped, shut down, or the sorter disconnected or failed; nothing more can be done until restarted.
                if (not self.__is_aborted):
                    self.__was_interrupted = True
                if (self.__run_state == WorkflowExecutorRunState.RUNNING):
                    self.__run_state = WorkflowExecutorRunState.STOPPED
            except Exception as e:
                print(f"Workflow failed: {e}")
                self.__error = str(e)
                self.__run_state = WorkflowExecutorRunState.ERROR
            self.__identifying_card = False
            self.__identifying_card_foil = False
            self.__is_cycle_running = False


    def __track_card(self, card_identity, bin_index):
        if (card_identity == None):
            return

        self.__card_list.add(card_identity, bin_index, 1)

    def get_workflow(self):
        return self.__workflow

    # Whether a card is part way through being sorted. Pausing only takes effect once it's done.
    def is_cycle_running(self):
        return self.__is_cycle_running

    # Returns true if currnetly in the process of identifying the next card.
    def is_identifying_card(self):
        return self.__identifying_card
    
    # Returns true if currnetly in the process of identifying if the card is foil.
    def is_identifying_card_foil(self):
        return self.__identifying_card_foil    
    
    # Returns the identity of the last card identified.
    def get_last_card_identity(self):
        return self.__last_card_identity

    # Returns the number of cards in a bin
    def get_bin_card_count(self, bin_index):
        return self.__workflow_state.get_bin_card_count(bin_index)

    # Returns the capacity of a bin
    def get_bin_card_capacity(self, bin_index):
        return self.__workflow_state.get_bin_card_capacity(bin_index)

    # Sorts one card, raising WorkflowAbortedException at the next wait for the sorter if emergency stopped.
    def __run_cycle(self):
        # If this is the first execution, then home first.
        if (not self.__is_homed):
            self.__run_sorter_operation(self.__card_sorter.home)
            self.__wait_until_sorter_idle()
            self.__is_homed = True
        
        cycle_start_time = time.monotonic()
        card_stats = CardStats()
        self.__phase_start_time = cycle_start_time

        # A card the last delivery didn't drop would go to the next card's bin with it. While the funnel is still at the
        # last card's bin, that's checked once the card has had time to fall instead.
        if (self.__delivering_bin_index == None):
            self.__run_sorter_operation(self.__card_sorter.check_slide_card)
            self.__wait_until_sorter_idle()
            if (self.__card_sorter.get_slide_card_present()):
                self.__report_stuck_card(CARD_LEFT_IN_MOVER_MESSAGE)
                return

            # A card that didn't drop leaves the funnel open at its bin.
            if (self.__card_sorter.get_servo_state()):
                self.__run_sorter_operation(self.__card_sorter.close_servo)

        # Load the next card to the top of the stack.
        self.__run_sorter_operation(self.__card_sorter.load_card)
        self.__wait_until_sorter_idle()
        self.__end_phase(card_stats, "Load")

        # The probe found no card before the stack ran out of travel.
        if (self.__card_sorter.is_magazine_empty()):
            if (self.__finish_delivery()):
                self.__run_state = WorkflowExecutorRunState.COMPLETED
            return

        # The last card has fallen while this one was loaded. The funnel moves back while this one is imaged.
        if (not self.__finish_delivery()):
            return
        self.__end_phase(card_stats, "Return")

        self.__identifying_card = True

        # Get an webcam capture of the current card.
        self.__run_sorter_operation(self.__card_sorter.request_new_card_image)
        self.__wait_until_sorter_idle()
        card_stats.image_transfer_bytes += self.__card_sorter.get_card_image_transfer_size()
        self.__end_phase(card_stats, "Capture")

        card_image = self.__card_sorter.get_card_image()
        card_identity = self.__card_identifier.identify_card(card_image, use_ocr = False)

        # The LEDs' glare can hide the art; lit by one LED at a time it falls somewhere different in each image.
        led_card_images = None
        if (card_identity == None):
            led_card_images = self.__capture_led_card_images(card_stats)
            card_identity = self.__card_identifier.identify_card(self.__card_identifier.remove_glare(led_card_images))
            card_stats.needed_glare_removal = True
        self.__end_phase(card_stats, "Identify")

        if (card_identity != None):
            
            # If its ever been printed in foil get multiple images to determine if its foil.
            finishes = card_identity.info.attributes[CardFieldName.FINISHES]
            if (CardFinish.FOIL in finishes):
                self.__identifying_card_foil = True
                if (len(finishes) == 1):
                    card_identity.is_foil = True
                elif (self.__workflow_depends_on_foil or not self.__settings.skip_unneeded_foil_check):
                    # Grab images with various LED's on/off to dermine if this is a foil
                    if (led_card_images == None):
                        led_card_images = self.__capture_led_card_images(card_stats)
                    light_cards = []
                    for foil_image in led_card_images:
                        if (card_identity.flipped):
                            foil_image = foil_image.transpose(method=Image.ROTATE_180)
                        light_cards.append(foil_image)

                    card_identity.is_foil = self.__card_identifier.identify_foil(light_cards)       
                    card_stats.foil_checked = True
                self.__identifying_card_foil = False

            print(f"Card={card_identity.info.name} Foil={card_identity.is_foil}")

        self.__end_phase(card_stats, "Foil Check")

        # A card that wasn't identified was below the image match's threshold, so its title was read too.
        card_stats.identified = (card_identity != None)
        card_stats.needed_ocr = (card_identity == None or card_identity.used_ocr)
        if (card_identity != None):
            card_stats.card_id = card_identity.info.id
            card_stats.name = card_identity.info.name
            card_stats.is_foil = card_identity.is_foil
            card_stats.flipped = card_identity.flipped
            card_stats.value = card_identity.info.attributes.get(CardFieldName.PRICE_USD_FOIL if card_identity.is_foil else CardFieldName.PRICE_USD_NONFOIL, 0.0)
            if (not card_identity.used_ocr):
                card_stats.match_confidence = card_identity.confidence

        # Bins are only chosen, and the card counted, once it's in the funnel, as a card that won't feed is taken out by hand.
        if (not self.__dispense_card()):
            self.__identifying_card = False
            self.__report_stuck_card(f"A card could not be fed into the card mover after {self.__settings.card_feed_attempts} attempts.")
            return
        card_stats.feed_attempts = self.__feed_attempts
        card_stats.nip_clears = self.__nip_clears
        self.__end_phase(card_stats, "Feed")

        # Match the workflow rules to select the correct bin for this card.
        target_bin_index = self.__workflow_state.select_bin(card_identity)

        self.__identifying_card = False
        self.__last_card_identity = card_identity
        
        self.__track_card(card_identity, target_bin_index)
        
        # Deliver the card to the selected bin. Moving the funnel away with the card caught in its throat would bend it, so
        # it waits at the bin, open, until the card has gone: while the next card is loaded, unless the run is about to stop.
        self.__run_sorter_operation(self.__card_sorter.drop_dispensed_card_in_bin, target_bin_index)
        self.__wait_until_sorter_idle()
        self.__delivering_bin_index = target_bin_index
        if (self.__run_state != WorkflowExecutorRunState.RUNNING or self.__workflow_state.any_bins_full()):
            self.__finish_delivery()

        self.__end_phase(card_stats, "Deliver")
        card_stats.cycle_duration = time.monotonic() - cycle_start_time
        self.__stats.add_card(card_stats)

    # Waits for the card dropped at a bin to leave the funnel, then closes it and moves back to the load position. Returns
    # whether the card left.
    def __finish_delivery(self):
        if (self.__delivering_bin_index == None):
            return True
        bin_index = self.__delivering_bin_index
        self.__delivering_bin_index = None
        if (not self.__wait_for_slide_card(False)):
            self.__report_stuck_card(CARD_LEFT_IN_MOVER_MESSAGE)
            return False
        self.__run_sorter_operation(self.__card_sorter.return_from_bin, bin_index)
        self.__wait_until_sorter_idle()
        return True

    # Images of the card each lit by one of a few LEDs spread around the ring.
    def __capture_led_card_images(self, card_stats):
        images = []
        led_count = 3
        led_step = 12 // led_count
        for i in range(led_count):
            self.__run_sorter_operation(self.__card_sorter.request_new_card_image_led_controlled, i * led_step)
            self.__wait_until_sorter_idle()
            card_stats.image_transfer_bytes += self.__card_sorter.get_card_image_transfer_size()
            images.append(self.__card_sorter.get_card_image())
        return images

    # Records how long the part of the cycle since the last one took.
    def __end_phase(self, card_stats, phase):
        now = time.monotonic()
        card_stats.phase_durations[phase] = now - self.__phase_start_time
        self.__phase_start_time = now

    def __report_stuck_card(self, message):
        self.__stats.add_stuck_card()
        self.__stuck_card_message = message
        self.__run_state = WorkflowExecutorRunState.CARD_STUCK

    # Feeds the card on top of the stack into the funnel, feeding it again if the funnel's sensor doesn't see it arrive.
    # Returns whether it arrived.
    def __dispense_card(self):
        self.__nip_clears = 0
        for attempt in range(self.__settings.card_feed_attempts):
            self.__feed_attempts = attempt + 1
            # A retry probes for the top of the stack again, as each feed backs the stack off.
            if (attempt == 0):
                self.__run_sorter_operation(self.__card_sorter.dispense_card)
            else:
                print(f"Card not seen in the funnel, feeding again (attempt {attempt + 1} of {self.__settings.card_feed_attempts}).")
                self.__run_sorter_operation(self.__card_sorter.feed_card)
            if (self.__wait_for_slide_card(True)):
                return True

            # A stalled motor can leave the card in the nip; feeding another would push it out on top of this one.
            print("Card not seen in the funnel, running the roller on to clear the nip.")
            self.__nip_clears += 1
            self.__run_sorter_operation(self.__card_sorter.clear_nip)
            if (self.__wait_for_slide_card(True)):
                return True
        return False

    # Returns whether the funnel's sensor comes to show a card present or not, once the last moves have finished. The card
    # can still be sliding into or out of the funnel by then, so it's watched for a while rather than read once; feeding
    # again too soon would feed a second card on top of it.
    def __wait_for_slide_card(self, present):
        deadline = None
        while (deadline == None or time.monotonic() < deadline):
            self.__run_sorter_operation(self.__card_sorter.check_slide_card)
            self.__wait_until_sorter_idle()
            if (self.__card_sorter.get_slide_card_present() == present):
                return True
            if (deadline == None):
                deadline = time.monotonic() + self.__settings.card_feed_wait_time
        return False

    # Marks all bins as containing no cards.
    def mark_bins_as_empty(self):
        return self.__workflow_state.mark_bins_as_empty()

    # Starts running the workflow from the beginning
    def start(self, workflow):
        if (self.__run_state != WorkflowExecutorRunState.STOPPED and self.__run_state != WorkflowExecutorRunState.COMPLETED and self.__run_state != WorkflowExecutorRunState.BIN_FULL and self.__run_state != WorkflowExecutorRunState.ERROR):
            raise WorkflowExecutorInvalidStateException()
        self.__is_homed = False
        self.__is_aborted = False
        self.__delivering_bin_index = None
        self.__workflow = workflow
        self.__workflow_state = WorkflowExecutionState(self.__workflow)
        self.__workflow_depends_on_foil = workflow.depends_on_foil()
        self.__stats.reset()
        self.__run_state = WorkflowExecutorRunState.RUNNING

    # Stops running the workflow 
    def stop(self):
        if (self.__run_state != WorkflowExecutorRunState.RUNNING):
            raise WorkflowExecutorInvalidStateException()
        self.__run_state = WorkflowExecutorRunState.STOPPED

    # Stops running the workflow straight away, abandoning the card being sorted; the sorter must be stopped as well.
    def emergency_stop(self):
        self.__is_aborted = True
        self.__run_state = WorkflowExecutorRunState.STOPPED

    # Ends the executor's thread, abandoning anything in progress. Call when discarding the executor.
    def shutdown(self):
        self.__is_shut_down = True
        self.emergency_stop()

    # Whether the workflow was cut short by the sorter disconnecting or failing.
    def was_interrupted(self):
        return self.__was_interrupted

    # Why the workflow stopped in the ERROR state.
    def get_error(self):
        return self.__error

    # Acknowledges an error, leaving the workflow stopped.
    def clear_error(self):
        if (self.__run_state == WorkflowExecutorRunState.ERROR):
            self.__run_state = WorkflowExecutorRunState.STOPPED

    # Pauses execution
    def pause(self):
        if (self.__run_state != WorkflowExecutorRunState.RUNNING):
            raise WorkflowExecutorInvalidStateException()
        self.__run_state = WorkflowExecutorRunState.PAUSED

    # What went wrong with the card that has to be removed by hand.
    def get_stuck_card_message(self):
        return self.__stuck_card_message

    # Pauses once a stuck card has been reported, so it can be removed by hand and the workflow resumed.
    def acknowledge_stuck_card(self):
        if (self.__run_state == WorkflowExecutorRunState.CARD_STUCK):
            self.__run_state = WorkflowExecutorRunState.PAUSED

    # Resumes previously paused executions, or carries on once full bins have been emptied.
    def resume(self):
        if (self.__run_state != WorkflowExecutorRunState.PAUSED and self.__run_state != WorkflowExecutorRunState.BIN_FULL):
            raise WorkflowExecutorInvalidStateException()
        self.__run_state = WorkflowExecutorRunState.RUNNING

    # Returns the current running state of the executor.
    def get_run_state(self):
        return self.__run_state 

