# Libre Card Sorter
# Copyright (C) 2026 Tim Leonard, All Rights Reserved

# Works as a fairly simple websocket command relay.
#
# The messages currently recieved are:
#
#    send_serial        [args]                 Sends a gcode command to grbl.
#    capture_webcam                            Captures a webcam image.
#    set_webcam_crop    left right top bottom
#    batch\n[messages]                         Runs several of the messages above, one per line, in order.
#
# The messages sent are:
#    
#    unknown_command                           Sent if the last command was unknown.
#    unknown_command_format                    Sent if the last command has incorrect argument format
#    recv_serial                               Contains serial data recieves from grbl.
#    webcam_data       [data]                  Contains a serialized jpeg of the camera.
#

# todo
# Figure out best properties of v4l2-ctl -d /dev/video0 --all

import asyncio
import collections
import cv2
from websockets.sync.server import serve
import threading
import time
import pybase64
import serial

serial_id = "/dev/serial/by-id/usb-STMicroelectronics_MARLIN_STM32G0B1RE_CDC_in_FS_Mode_204D366C594D-if00"
serial_baud_rate = 250000

serial_instance = None
serial_send_queue = []
serial_send_mutex = threading.Lock()

# Messages waiting to run, as (websocket, message). They're held here rather than sent on to Marlin, as Marlin runs
# whatever reaches its own queue even after an M410, so only one line is ever sent to it before it's acknowledged.
command_queue = collections.deque()
command_condition = threading.Condition()
serial_oks_pending = 0

server_thread = None
server_instance = None
client_connections = []
client_connections_lock = threading.Lock()

class Settings:
    webcam_crop_left = 0.2925
    webcam_crop_right = 0.8
    webcam_crop_top = 0.043
    webcam_crop_bottom = 0.992
    webcam_resize_width = 224
    webcam_resize_height = 224
    webcam_frame_width = 1280
    webcam_frame_height = 960
    webcam_fps = 30
    webcam_exposure = 160
    webcam_focus = 64
    webcam_white_balance = 4200

settings = Settings()
camera = None
video_capture = None

class VideoCapture:
    def __init__(self, cam):
        self.cap = cam
        self.lock = threading.Lock()
        self.grabbed = threading.Condition(self.lock)
        self.grab_count = 0
        self.stopped = False
        self.t = threading.Thread(target=self._reader)
        self.t.daemon = True
        self.t.start()

    def _reader(self):
        while not self.stopped:
            with self.lock:
                ret = self.cap.grab()
                self.grab_count += 1
                self.grabbed.notify_all()
            if not ret:
                print("Camera grab failed, no further frames will be captured")
                break

    def read(self):
        with self.lock:
            # Ensure we capture a later frame after RGB lights/etc are turned on.
            target = self.grab_count + 2
            self.grabbed.wait_for(lambda: self.grab_count >= target, timeout=10)
            ret, frame = self.cap.retrieve()
        return frame if ret else None

    def release(self):
        self.stopped = True
        self.t.join()
        self.cap.release()

def broadcast(msg):
    global server_instance
    global client_connections
    global client_connections_lock

    with client_connections_lock:
        for websocket in client_connections:
            # A client can close before its handler removes it; failing here would end the serial loop that calls this.
            try:
                websocket.send(msg)
            except Exception:
                pass

def open_camera():
    global camera
    global video_capture
    global settings

    # We re-open the camera each time to ensure any
    # adjustments (brightness/focus/etc) take effect.

    index = 0
    while (True):
        camera_name = f"/dev/video{index % 4}"
        print(f"Setting up camera {camera_name} ...")
        camera = cv2.VideoCapture(camera_name, cv2.CAP_V4L2)
        camera.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        camera.set(cv2.CAP_PROP_FRAME_WIDTH, settings.webcam_frame_width)
        camera.set(cv2.CAP_PROP_FRAME_HEIGHT, settings.webcam_frame_height)
        camera.set(cv2.CAP_PROP_FPS, settings.webcam_fps)
        camera.set(cv2.CAP_PROP_AUTO_EXPOSURE, 1)
        camera.set(cv2.CAP_PROP_EXPOSURE, settings.webcam_exposure)
        camera.set(cv2.CAP_PROP_AUTOFOCUS, 0)
        camera.set(cv2.CAP_PROP_FOCUS, settings.webcam_focus)
        camera.set(cv2.CAP_PROP_AUTO_WB, 0)
        camera.set(cv2.CAP_PROP_WB_TEMPERATURE, settings.webcam_white_balance)

        index += 1
        if not camera.isOpened():
            print("- Failed to open camera, retrying in 5 seconds ...")
            time.sleep(5)
        else:
            break

    video_capture = VideoCapture(camera)

def close_camera():
    global camera
    global video_capture

    print("Closing camera")
    video_capture.release()
    video_capture = None
    camera = None

def send_image(websocket, frame):
    print("Saving as jpeg ...")
    ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])

    print("Base64 Encoding ...")
    jpeg_base64 = pybase64.b64encode(jpeg.tobytes()).decode("ascii")

    print(f"Image is {len(jpeg_base64)} bytes, sending...")
    websocket.send(f"webcam_data {jpeg_base64}")
    websocket.send(f"ok")
    print(f"Finished send.")

def parse_message(websocket, cmd, cmd_args):
    global video_capture
    global settings

    if (cmd == "capture_webcam"):
        print("Capturing webcam image ...")

        frame = video_capture.read() if video_capture else None
        if frame is None:
            print("Failed to read webcam frame")
            websocket.send("webcam_capture_failed")
            return

        # OpenCV rather than PIL, as on the CB1 it crops, resizes and encodes a frame in a fifth of the time.
        print("Cropping ...")
        height, width = frame.shape[:2]
        frame = frame[int(height * settings.webcam_crop_top):int(height * settings.webcam_crop_bottom), int(width * settings.webcam_crop_left):int(width * settings.webcam_crop_right)]

        if (settings.webcam_resize_width > 0 and settings.webcam_resize_height > 0):
            print("Resizing ...")
            frame = cv2.resize(frame, (settings.webcam_resize_width, settings.webcam_resize_height), interpolation=cv2.INTER_AREA)

        send_image(websocket, frame)
    elif (cmd == "set_setting"):
        if (len(cmd_args) == 2):
            name = cmd_args[0]
            value = cmd_args[1]
            existing_value = getattr(settings, name, None)
            if (existing_value == None):
                websocket.send("unknown_setting")
            else:
                valid_setting = True

                if (isinstance(existing_value, int)):
                    setattr(settings, name, int(value))
                elif (isinstance(existing_value, float)):
                    setattr(settings, name, float(value))
                elif (isinstance(existing_value, str)):
                    setattr(settings, name, value)
                else:        
                    websocket.send("unsupported_setting")
                    valid_setting = False

                # If we changed a webcam setting then close/reopen to reapply settings.
                if (valid_setting):
                    websocket.send(f"echo {name}: {value}")
                    websocket.send(f"ok")
        else:
            websocket.send("unknown_message_format")
    elif (cmd == "reset_webcam"):
        websocket.send("echo resetting camera")
        close_camera()
        open_camera()
        websocket.send(f"ok")
    elif (cmd == "get_setting"):
        if (len(cmd_args) == 1):
            name = cmd_args[0]
            value = str(getattr(settings, name))
            websocket.send(f"{name}: {value}")
            websocket.send(f"ok")
        else:
            websocket.send("unknown_message_format")
    else:
        websocket.send("unknown_message")

def client_loop(websocket):
    global client_connections
    global client_connections_lock

    # Kept, as the address can't be read once the socket has closed.
    address = f"{websocket.remote_address[0]}:{websocket.remote_address[1]}"
    print(f"Client connected: {address}")
    with client_connections_lock:
        client_connections.append(websocket)

    try:
        for message in websocket:
            if (message.startswith("send_serial M410")):
                emergency_stop()
            elif (message.startswith("batch\n")):
                queue_messages(websocket, message.split("\n")[1:])
            else:
                queue_messages(websocket, [message])
    finally:
        with command_condition:
            for item in list(command_queue):
                if (item[0] == websocket):
                    command_queue.remove(item)
        with client_connections_lock:
            client_connections.remove(websocket)
        print(f"Client disconnected: {address}")

def queue_messages(websocket, messages):
    with command_condition:
        for message in messages:
            command_queue.append((websocket, message))
        command_condition.notify_all()

# Marlin's emergency parser halts movement as soon as the M410 arrives. Messages still waiting are dropped, each
# acknowledged so the client can account for everything it sent.
def emergency_stop():
    global serial_oks_pending
    with command_condition:
        dropped = list(command_queue)
        command_queue.clear()
        serial_oks_pending += 1
        serial_send("M410")
    for websocket, message in dropped:
        try:
            websocket.send("ok")
        except Exception:
            pass

# Runs queued messages in order, sending each gcode line once every earlier one has been acknowledged, so other
# messages (e.g. a capture after lighting the LEDs) still follow the moves before them.
def command_runner():
    global serial_oks_pending
    while (True):
        with command_condition:
            command_condition.wait_for(lambda: len(command_queue) > 0 and serial_oks_pending == 0)
            websocket, message = command_queue.popleft()
            cmd_split = message.split(" ")
            if (cmd_split[0] == "send_serial"):
                serial_oks_pending += 1
                serial_send(' '.join(cmd_split[1:]))
                continue
        try:
            parse_message(websocket, cmd_split[0], cmd_split[1:])
        except Exception as e:
            print(f"Failed to run {message}: {e}")

def serial_send(line):
    global serial_send_mutex
    global serial_send_queue
    print(f"> {line}")
    with serial_send_mutex:
        serial_send_queue.append(line)

def serial_recv(line):
    global serial_oks_pending
    print(f"< {line}")
    stripped = line.strip()
    if (stripped == "ok" or stripped.startswith("Error:")):
        with command_condition:
            if (stripped == "ok"):
                serial_oks_pending = max(0, serial_oks_pending - 1)
            else:
                # The client stops on an error, so nothing more it asked for should run. Marlin may not acknowledge the
                # line that failed, which would otherwise hold up everything sent after reconnecting.
                command_queue.clear()
                serial_oks_pending = 0
            command_condition.notify_all()
    broadcast(f"recv_serial {line}")

def serve_main():
    global server_instance
    ip = "0.0.0.0"
    port = 8321
    server_instance = serve(client_loop, ip, port, max_size=(32*1024*1024))
    print(f"Now serving on ws://{ip}:{port}")
    server_instance.serve_forever()

if __name__ == "__main__":
    print("==================================================================================")
    print(" Card Sorter - Websocket Server")
    print("==================================================================================")

    # Setup serial
    print("Setting up serial ...")
    serial_instance = serial.Serial(serial_id, serial_baud_rate, timeout=0)

    threading.Thread(target=command_runner, daemon=True).start()

    # Run the websocket server
    print("Setting up server ...")
    server_thread = threading.Thread(target=serve_main)
    server_thread.start()

    # Setup camera connection
    open_camera()

    # Just chug away reading serial input
    print("Running")
    line_read_buffer = ""
    while (True):

        while (True):
            read_bytes = serial_instance.read()
            if (len(read_bytes) == 0):
                break
            char = chr(read_bytes[0])
            if (char == '\n'):
                serial_recv(line_read_buffer)
                line_read_buffer = ""
            else:
                line_read_buffer += char

        with serial_send_mutex:
            for line in serial_send_queue:
                print(f"Sending serial: {line}")
                serial_instance.write((line + "\n").encode("ascii"))
            serial_send_queue = []

        time.sleep(0.001)
