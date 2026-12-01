# AbletonMCP/init.py
from __future__ import absolute_import, print_function, unicode_literals

from _Framework.ControlSurface import ControlSurface
import socket
import json
import threading
import time
import traceback

# Change queue import for Python 2
try:
    import Queue as queue  # Python 2
except ImportError:
    import queue  # Python 3

# Constants for socket communication
DEFAULT_PORT = 9877
HOST = "localhost"

def create_instance(c_instance):
    """Create and return the AbletonMCP script instance"""
    return AbletonMCP(c_instance)

# ── コマンド表（単一の真実源）────────────────────────────────────────
# ここが唯一の定義。メインスレッドで実行すべきか否かの判定にも、クライアントへ
# 返す get_command_list にも、同じ集合を使う。以前は Remote Script 側の白リストと
# ableton_cli/connection.py の is_modifying が別々に存在し、後者への登録漏れで
# 5 コマンドが待機処理なしのまま出荷された。二度と同期を人手に頼らないための構成。

MODIFYING_COMMANDS = frozenset([
    "create_midi_track", "create_audio_track", "set_track_name",
    "create_clip", "add_notes_to_clip", "set_clip_name", "set_clip_loop",
    "set_clip_warp", "set_clip_warp_tempo",
    "set_tempo", "fire_clip", "stop_clip",
    "start_playback", "stop_playback", "load_browser_item",
    "load_browser_item_to_slot", "load_browser_item_to_arrangement",
    "set_track_mute", "set_track_solo", "set_track_volume",
    "set_track_pan", "set_track_send",
    "delete_track", "duplicate_clip_to_arrangement",
    "set_device_parameter", "delete_device", "set_clip_envelope",
])

# 状態は変えないが Live のオブジェクトに触るため、やはりメインスレッドが要るもの。
READ_ON_MAIN_THREAD = frozenset(["get_clip_notes", "get_device_parameters",
                                 "get_clip_warp_markers"])

MAIN_THREAD_COMMANDS = MODIFYING_COMMANDS | READ_ON_MAIN_THREAD


def parse_display_db(text):
    """Turn what Live shows on a fader into a number. "-4.6 dB" -> -4.6.

    Kept separate from the Live objects so it can be tested. Two things it has
    to survive: locales that use a comma decimal separator, and the bottom of
    the fader, which reads "-inf". Anything unparseable is treated as silence
    rather than raising, so a display format we have not seen cannot abort a
    volume change mid-bisection.
    """
    s = text.replace("dB", "").strip().replace(",", ".")
    if s.lower().startswith("-inf") or s.startswith("-\u221e"):
        return -999.0
    try:
        return float(s)
    except ValueError:
        return -999.0


def solve_for_db(target, lo, hi, as_db, passes=40):
    """Find the parameter value whose displayed dB is closest to target.

    Live's mixer volume is a 0-1 parameter on a non-linear curve with no dB
    setter, but the mapping is monotonic, so bisection on the displayed value
    converges on exactly what the user sees rather than an approximation.

    Returns (value, clamped). clamped is True when target lies outside the
    fader's range and the search settled on an end stop instead — the caller
    should report that rather than claim it set the requested level.

    Two details that are easy to get wrong, and did:

    - The loop's invariant is as_db(lo) < target <= as_db(hi), so the value that
      actually reaches the target is hi, not the midpoint. Live quantises the
      display to 0.1 dB, and returning (lo + hi) / 2 lands one step low.
    - Out of range is decided by comparing against the end stops, not by a
      tolerance on the result. A tolerance the size of the display quantisation
      flags legitimate hits as clamped whenever rounding falls the wrong way.
    """
    if target > as_db(hi):
        return hi, True
    if target < as_db(lo):
        return lo, True
    for _ in range(passes):
        mid = (lo + hi) / 2.0
        if as_db(mid) < target:
            lo = mid
        else:
            hi = mid
    return hi, False


class AbletonMCP(ControlSurface):
    """AbletonMCP Remote Script for Ableton Live"""
    
    def __init__(self, c_instance):
        """Initialize the control surface"""
        ControlSurface.__init__(self, c_instance)
        self.log_message("AbletonMCP Remote Script initializing...")
        
        # Socket server for communication
        self.server = None
        self.client_threads = []
        self.server_thread = None
        self.running = False
        
        # Cache the song reference for easier access
        self._song = self.song()
        
        # Start the socket server
        self.start_server()
        
        self.log_message("AbletonMCP initialized")
        
        # Show a message in Ableton
        self.show_message("AbletonMCP: Listening for commands on port " + str(DEFAULT_PORT))
    
    def disconnect(self):
        """Called when Ableton closes or the control surface is removed"""
        self.log_message("AbletonMCP disconnecting...")
        self.running = False
        
        # Stop the server
        if self.server:
            try:
                self.server.close()
            except:
                pass
        
        # Wait for the server thread to exit
        if self.server_thread and self.server_thread.is_alive():
            self.server_thread.join(1.0)
            
        # Clean up any client threads
        for client_thread in self.client_threads[:]:
            if client_thread.is_alive():
                # We don't join them as they might be stuck
                self.log_message("Client thread still alive during disconnect")
        
        ControlSurface.disconnect(self)
        self.log_message("AbletonMCP disconnected")
    
    def start_server(self):
        """Start the socket server in a separate thread"""
        try:
            self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self.server.bind((HOST, DEFAULT_PORT))
            self.server.listen(5)  # Allow up to 5 pending connections
            
            self.running = True
            self.server_thread = threading.Thread(target=self._server_thread)
            self.server_thread.daemon = True
            self.server_thread.start()
            
            self.log_message("Server started on port " + str(DEFAULT_PORT))
        except Exception as e:
            self.log_message("Error starting server: " + str(e))
            self.show_message("AbletonMCP: Error starting server - " + str(e))
    
    def _server_thread(self):
        """Server thread implementation - handles client connections"""
        try:
            self.log_message("Server thread started")
            # Set a timeout to allow regular checking of running flag
            self.server.settimeout(1.0)
            
            while self.running:
                try:
                    # Accept connections with timeout
                    client, address = self.server.accept()
                    self.log_message("Connection accepted from " + str(address))
                    self.show_message("AbletonMCP: Client connected")
                    
                    # Handle client in a separate thread
                    client_thread = threading.Thread(
                        target=self._handle_client,
                        args=(client,)
                    )
                    client_thread.daemon = True
                    client_thread.start()
                    
                    # Keep track of client threads
                    self.client_threads.append(client_thread)
                    
                    # Clean up finished client threads
                    self.client_threads = [t for t in self.client_threads if t.is_alive()]
                    
                except socket.timeout:
                    # No connection yet, just continue
                    continue
                except Exception as e:
                    if self.running:  # Only log if still running
                        self.log_message("Server accept error: " + str(e))
                    time.sleep(0.5)
            
            self.log_message("Server thread stopped")
        except Exception as e:
            self.log_message("Server thread error: " + str(e))
    
    def _handle_client(self, client):
        """Handle communication with a connected client"""
        self.log_message("Client handler started")
        client.settimeout(None)  # No timeout for client socket
        buffer = ''  # Changed from b'' to '' for Python 2
        
        try:
            while self.running:
                try:
                    # Receive data
                    data = client.recv(8192)
                    
                    if not data:
                        # Client disconnected
                        self.log_message("Client disconnected")
                        break
                    
                    # Accumulate data in buffer with explicit encoding/decoding
                    try:
                        # Python 3: data is bytes, decode to string
                        buffer += data.decode('utf-8')
                    except AttributeError:
                        # Python 2: data is already string
                        buffer += data
                    
                    try:
                        # Try to parse command from buffer
                        command = json.loads(buffer)  # Removed decode('utf-8')
                        buffer = ''  # Clear buffer after successful parse
                        
                        self.log_message("Received command: " + str(command.get("type", "unknown")))
                        
                        # Process the command and get response
                        response = self._process_command(command)
                        
                        # Send the response with explicit encoding
                        try:
                            # Python 3: encode string to bytes
                            client.sendall(json.dumps(response).encode('utf-8'))
                        except AttributeError:
                            # Python 2: string is already bytes
                            client.sendall(json.dumps(response))
                    except ValueError:
                        # Incomplete data, wait for more
                        continue
                        
                except Exception as e:
                    self.log_message("Error handling client data: " + str(e))
                    self.log_message(traceback.format_exc())
                    
                    # Send error response if possible
                    error_response = {
                        "status": "error",
                        "message": str(e)
                    }
                    try:
                        # Python 3: encode string to bytes
                        client.sendall(json.dumps(error_response).encode('utf-8'))
                    except AttributeError:
                        # Python 2: string is already bytes
                        client.sendall(json.dumps(error_response))
                    except:
                        # If we can't send the error, the connection is probably dead
                        break
                    
                    # For serious errors, break the loop
                    if not isinstance(e, ValueError):
                        break
        except Exception as e:
            self.log_message("Error in client handler: " + str(e))
        finally:
            try:
                client.close()
            except:
                pass
            self.log_message("Client handler stopped")
    
    def _process_command(self, command):
        """Process a command from the client and return a response"""
        command_type = command.get("type", "")
        params = command.get("params", {})
        
        # Initialize response
        response = {
            "status": "success",
            "result": {}
        }
        
        try:
            # Route the command to the appropriate handler
            if command_type == "get_session_info":
                response["result"] = self._get_session_info()
            elif command_type == "get_track_info":
                track_index = params.get("track_index", 0)
                response["result"] = self._get_track_info(track_index)
            # Commands that modify Live's state should be scheduled on the main thread
            elif command_type in MAIN_THREAD_COMMANDS:
                # Use a thread-safe approach with a response queue
                response_queue = queue.Queue()
                
                # Define a function to execute on the main thread
                def main_thread_task():
                    try:
                        result = None
                        if command_type == "create_midi_track":
                            index = params.get("index", -1)
                            result = self._create_midi_track(index)
                        elif command_type == "create_audio_track":
                            index = params.get("index", -1)
                            result = self._create_audio_track(index)
                        elif command_type == "set_track_name":
                            track_index = params.get("track_index", 0)
                            name = params.get("name", "")
                            result = self._set_track_name(track_index, name)
                        elif command_type == "create_clip":
                            track_index = params.get("track_index", 0)
                            clip_index = params.get("clip_index", 0)
                            length = params.get("length", 4.0)
                            result = self._create_clip(track_index, clip_index, length)
                        elif command_type == "add_notes_to_clip":
                            track_index = params.get("track_index", 0)
                            clip_index = params.get("clip_index", 0)
                            notes = params.get("notes", [])
                            result = self._add_notes_to_clip(track_index, clip_index, notes)
                        elif command_type == "set_clip_name":
                            track_index = params.get("track_index", 0)
                            clip_index = params.get("clip_index", 0)
                            name = params.get("name", "")
                            result = self._set_clip_name(track_index, clip_index, name)
                        elif command_type == "set_clip_loop":
                            result = self._set_clip_loop(
                                params.get("track_index", 0),
                                params.get("clip_index", 0),
                                params.get("loop_start", 0.0),
                                params.get("loop_end", 16.0),
                                params.get("looping", True),
                                params.get("set_markers", True),
                                params.get("view", "arrangement"),
                            )
                        elif command_type == "set_clip_warp":
                            result = self._set_clip_warp(
                                params.get("track_index", 0),
                                params.get("clip_index", 0),
                                params.get("warping", True),
                                params.get("warp_mode", None),
                                params.get("view", "arrangement"),
                            )
                        elif command_type == "set_clip_warp_tempo":
                            result = self._set_clip_warp_tempo(
                                params.get("track_index", 0),
                                params.get("clip_index", 0),
                                params.get("bpm"),
                                params.get("offset_s", 0.0),
                                params.get("anchor_beat", None),
                                params.get("view", "arrangement"),
                            )
                        elif command_type == "get_clip_warp_markers":
                            result = self._get_clip_warp_markers(
                                params.get("track_index", 0),
                                params.get("clip_index", 0),
                                params.get("view", "arrangement"),
                            )
                        elif command_type == "get_device_parameters":
                            result = self._get_device_parameters(
                                params.get("track_index", 0),
                                params.get("device_index", 0),
                            )
                        elif command_type == "set_device_parameter":
                            result = self._set_device_parameter(
                                params.get("track_index", 0),
                                params.get("device_index", 0),
                                params.get("parameter"),
                                params.get("value"),
                            )
                        elif command_type == "delete_device":
                            result = self._delete_device(
                                params.get("track_index", 0),
                                params.get("device_index", 0),
                            )
                        elif command_type == "set_clip_envelope":
                            result = self._set_clip_envelope(
                                params.get("track_index", 0), params.get("clip_index", 0),
                                params.get("device_index", 0), params.get("parameter"),
                                params.get("steps", []), params.get("arrangement", False))
                        elif command_type == "set_tempo":
                            tempo = params.get("tempo", 120.0)
                            result = self._set_tempo(tempo)
                        elif command_type == "fire_clip":
                            track_index = params.get("track_index", 0)
                            clip_index = params.get("clip_index", 0)
                            result = self._fire_clip(track_index, clip_index)
                        elif command_type == "stop_clip":
                            track_index = params.get("track_index", 0)
                            clip_index = params.get("clip_index", 0)
                            result = self._stop_clip(track_index, clip_index)
                        elif command_type == "start_playback":
                            result = self._start_playback()
                        elif command_type == "stop_playback":
                            result = self._stop_playback()
                        elif command_type == "load_instrument_or_effect":
                            track_index = params.get("track_index", 0)
                            uri = params.get("uri", "")
                            result = self._load_instrument_or_effect(track_index, uri)
                        elif command_type == "load_browser_item":
                            track_index = params.get("track_index", 0)
                            item_uri = params.get("item_uri", "")
                            result = self._load_browser_item(track_index, item_uri)
                        elif command_type == "load_browser_item_to_slot":
                            track_index = params.get("track_index", 0)
                            clip_index = params.get("clip_index", 0)
                            item_uri = params.get("item_uri", "")
                            result = self._load_browser_item_to_slot(track_index, clip_index, item_uri)
                        elif command_type == "set_track_mute":
                            result = self._set_track_mute(
                                params.get("track_index", 0), params.get("mute", True))
                        elif command_type == "set_track_solo":
                            result = self._set_track_solo(
                                params.get("track_index", 0), params.get("solo", True))
                        elif command_type == "set_track_volume":
                            result = self._set_track_volume(
                                params.get("track_index", 0), params.get("value", None),
                                params.get("db", None))
                        elif command_type == "set_track_pan":
                            result = self._set_track_pan(
                                params.get("track_index", 0), params.get("pan", 0.0))
                        elif command_type == "set_track_send":
                            result = self._set_track_send(
                                params.get("track_index", 0), params.get("send_index", 0),
                                params.get("value", None), params.get("db", None))
                        elif command_type == "delete_track":
                            result = self._delete_track(params.get("track_index", 0))
                        elif command_type == "duplicate_clip_to_arrangement":
                            result = self._duplicate_clip_to_arrangement(
                                params.get("track_index", 0), params.get("clip_index", 0),
                                params.get("start_time", 0.0))
                        elif command_type == "get_clip_notes":
                            result = self._get_clip_notes(
                                params.get("track_index", 0), params.get("clip_index", 0))
                        elif command_type == "load_browser_item_to_arrangement":
                            track_index = params.get("track_index", 0)
                            start_time = params.get("start_time", 0.0)
                            item_uri = params.get("item_uri", "")
                            file_path = params.get("file_path", "")
                            result = self._load_browser_item_to_arrangement(track_index, start_time, item_uri, file_path)
                        
                        # Put the result in the queue
                        response_queue.put({"status": "success", "result": result})
                    except Exception as e:
                        self.log_message("Error in main thread task: " + str(e))
                        self.log_message(traceback.format_exc())
                        response_queue.put({"status": "error", "message": str(e)})
                
                # Schedule the task to run on the main thread
                try:
                    self.schedule_message(0, main_thread_task)
                except AssertionError:
                    # If we're already on the main thread, execute directly
                    main_thread_task()
                
                # Wait for the response with a timeout
                try:
                    task_response = response_queue.get(timeout=10.0)
                    if task_response.get("status") == "error":
                        response["status"] = "error"
                        response["message"] = task_response.get("message", "Unknown error")
                    else:
                        response["result"] = task_response.get("result", {})
                except queue.Empty:
                    response["status"] = "error"
                    response["message"] = "Timeout waiting for operation to complete"
            elif command_type == "get_command_list":
                # NOTE: this outer chain assigns response["result"] directly.
                # The inner, main-thread chain uses a local `result` that is
                # handed back through the queue. Using the wrong one here fails
                # silently — the command reports success and returns nothing.
                response["result"] = {"modifying": sorted(MODIFYING_COMMANDS),
                                      "main_thread": sorted(MAIN_THREAD_COMMANDS)}
            elif command_type == "get_browser_item":
                uri = params.get("uri", None)
                path = params.get("path", None)
                response["result"] = self._get_browser_item(uri, path)
            elif command_type == "get_browser_categories":
                category_type = params.get("category_type", "all")
                response["result"] = self._get_browser_categories(category_type)
            elif command_type == "get_browser_items":
                path = params.get("path", "")
                item_type = params.get("item_type", "all")
                response["result"] = self._get_browser_items(path, item_type)
            # Add the new browser commands
            elif command_type == "get_browser_tree":
                category_type = params.get("category_type", "all")
                response["result"] = self.get_browser_tree(category_type)
            elif command_type == "get_browser_items_at_path":
                path = params.get("path", "")
                response["result"] = self.get_browser_items_at_path(path)
            else:
                response["status"] = "error"
                response["message"] = "Unknown command: " + command_type
        except Exception as e:
            self.log_message("Error processing command: " + str(e))
            self.log_message(traceback.format_exc())
            response["status"] = "error"
            response["message"] = str(e)
        
        return response
    
    # Command implementations
    
    def _get_session_info(self):
        """Get information about the current session"""
        try:
            result = {
                "tempo": self._song.tempo,
                "signature_numerator": self._song.signature_numerator,
                "signature_denominator": self._song.signature_denominator,
                "track_count": len(self._song.tracks),
                "return_track_count": len(self._song.return_tracks),
                "master_track": {
                    "name": "Master",
                    "volume": self._song.master_track.mixer_device.volume.value,
                    "panning": self._song.master_track.mixer_device.panning.value
                }
            }
            return result
        except Exception as e:
            self.log_message("Error getting session info: " + str(e))
            raise
    
    def _get_track_info(self, track_index):
        """Get information about a track"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            # Get clip slots
            clip_slots = []
            for slot_index, slot in enumerate(track.clip_slots):
                clip_info = None
                if slot.has_clip:
                    clip = slot.clip
                    clip_info = {
                        "name": clip.name,
                        "length": clip.length,
                        "is_playing": clip.is_playing,
                        "is_recording": clip.is_recording
                    }
                
                clip_slots.append({
                    "index": slot_index,
                    "has_clip": slot.has_clip,
                    "clip": clip_info
                })
            
            # Get devices
            devices = []
            for device_index, device in enumerate(track.devices):
                devices.append({
                    "index": device_index,
                    "name": device.name,
                    "class_name": device.class_name,
                    "type": self._get_device_type(device)
                })

            arrangement_clips = []
            for clip_index, clip in enumerate(track.arrangement_clips):
                arrangement_clips.append({
                    "index": clip_index,
                    "name": clip.name,
                    "start_time": clip.start_time,
                    "end_time": clip.end_time,
                    "length": clip.length,
                    "is_audio_clip": getattr(clip, "is_audio_clip", False),
                    "is_midi_clip": getattr(clip, "is_midi_clip", False),
                    # warping is audio-only: reading it on a MIDI clip *raises*
                    # (not AttributeError), so getattr's default will not catch
                    # it. Gate on is_audio_clip. looping/loop_* are valid for both.
                    "warping": (clip.warping
                                if getattr(clip, "is_audio_clip", False) else None),
                    "looping": getattr(clip, "looping", None),
                    "loop_start": getattr(clip, "loop_start", None),
                    "loop_end": getattr(clip, "loop_end", None),
                })
            
            result = {
                "index": track_index,
                "name": track.name,
                "is_audio_track": track.has_audio_input,
                "is_midi_track": track.has_midi_input,
                "mute": track.mute,
                "solo": track.solo,
                "arm": track.arm,
                "volume": track.mixer_device.volume.value,
                "panning": track.mixer_device.panning.value,
                "clip_slots": clip_slots,
                "arrangement_clips": arrangement_clips,
                "devices": devices
            }
            return result
        except Exception as e:
            self.log_message("Error getting track info: " + str(e))
            raise
    
    def _create_midi_track(self, index):
        """Create a new MIDI track at the specified index"""
        try:
            # Create the track
            self._song.create_midi_track(index)

            # Get the new track
            new_track_index = len(self._song.tracks) - 1 if index == -1 else index
            new_track = self._song.tracks[new_track_index]

            result = {
                "index": new_track_index,
                "name": new_track.name
            }
            return result
        except Exception as e:
            self.log_message("Error creating MIDI track: " + str(e))
            raise

    def _create_audio_track(self, index):
        """Create a new audio track at the specified index.

        Audio tracks are what sample clips (load_browser_item_to_arrangement /
        _to_slot) need — Live refuses to put an audio clip on a MIDI track.
        Mirrors _create_midi_track; only the Live API call differs.
        """
        try:
            self._song.create_audio_track(index)

            new_track_index = len(self._song.tracks) - 1 if index == -1 else index
            new_track = self._song.tracks[new_track_index]

            result = {
                "index": new_track_index,
                "name": new_track.name
            }
            return result
        except Exception as e:
            self.log_message("Error creating audio track: " + str(e))
            raise

    def _set_clip_loop(self, track_index, clip_index, loop_start, loop_end,
                       looping=True, set_markers=True, view="arrangement"):
        """Set a clip's loop region, in beats.

        Trimming a sample to a whole number of bars is how layers stay
        phase-aligned: load-arrangement drops the full file, whose warped
        length is rarely an integer number of bars, so without this the layers
        drift apart. Loop 0..N*4 on every clip and they realign every N bars.

        Works on arrangement clips (default) or session clips (view="session").
        """
        try:
            clip = self._resolve_clip(track_index, clip_index, view)

            loop_start = float(loop_start)
            loop_end = float(loop_end)
            if loop_end <= loop_start:
                raise ValueError("loop_end must be greater than loop_start")

            # loop_start/loop_end are only writable while the clip is looping.
            clip.looping = True
            # Widen the markers first so the loop can move without transiently
            # crossing a marker, set the loop end before the start (we grow
            # from the top, loop_start=0 in the common case), then tighten
            # markers back onto the loop.
            if set_markers:
                clip.start_marker = min(loop_start, clip.loop_start)
                clip.end_marker = max(loop_end, clip.loop_end)
            clip.loop_end = loop_end
            clip.loop_start = loop_start
            if set_markers:
                clip.start_marker = loop_start
                clip.end_marker = loop_end
            clip.looping = bool(looping)

            return {
                "name": clip.name,
                "looping": clip.looping,
                "loop_start": clip.loop_start,
                "loop_end": clip.loop_end,
                "start_marker": getattr(clip, "start_marker", None),
                "end_marker": getattr(clip, "end_marker", None),
                "length": clip.length,
            }
        except Exception as e:
            self.log_message("Error setting clip loop: " + str(e))
            raise

    def _set_clip_warp(self, track_index, clip_index, warping,
                       warp_mode=None, view="arrangement"):
        """Turn a clip's warp on/off (and optionally set its warp mode).

        Warp must be on for loop_start/loop_end to mean bars on the session
        grid; an unwarped sample's "beats" are just seconds and its bar
        boundaries are meaningless. warp_mode is Live's int enum (0=Beats,
        1=Tones, 2=Texture, 3=Re-Pitch, 4=Complex, 5=REX?, 6=Complex Pro).
        """
        try:
            clip = self._resolve_clip(track_index, clip_index, view)
            if not getattr(clip, "is_audio_clip", False):
                raise ValueError("warp only applies to audio clips")
            clip.warping = bool(warping)
            if warp_mode is not None and clip.warping:
                clip.warp_mode = int(warp_mode)
            return {
                "name": clip.name,
                "warping": clip.warping,
                "warp_mode": getattr(clip, "warp_mode", None),
                "length": clip.length,
            }
        except Exception as e:
            self.log_message("Error setting clip warp: " + str(e))
            raise
    
    
    @staticmethod
    def _warp_markers_of(clip):
        return [{"beat_time": m.beat_time, "sample_time": m.sample_time}
                for m in clip.warp_markers]

    def _get_clip_warp_markers(self, track_index, clip_index, view="arrangement"):
        """Read an audio clip's warp markers (beat_time <-> sample_time in seconds)."""
        clip = self._resolve_clip(track_index, clip_index, view)
        if not getattr(clip, "is_audio_clip", False):
            raise ValueError("warp markers only exist on audio clips")
        markers = self._warp_markers_of(clip)
        segs = []
        for a, b in zip(markers, markers[1:]):
            ds = b["sample_time"] - a["sample_time"]
            segs.append(60.0 * (b["beat_time"] - a["beat_time"]) / ds if ds > 0 else None)
        return {"name": clip.name, "warping": clip.warping,
                "markers": markers, "segment_bpm": segs}

    def _set_clip_warp_tempo(self, track_index, clip_index, bpm, offset_s=0.0,
                             anchor_beat=None, view="arrangement"):
        """Declare the sample's true tempo: beat 0 <-> offset_s, constant bpm after.

        Live's auto-warp often assigns a loop the *project* tempo instead of the
        tempo it was played at. A 100 BPM loop read as 99 BPM runs 0.32 beat
        ahead after 8 bars, so a snare in it rushes and snaps back every loop.
        This replaces every marker with two: (0, offset_s) and
        (anchor_beat, offset_s + anchor_beat * 60 / bpm). Live extends the last
        segment's tempo past the final marker, so the whole clip plays at bpm.

        anchor_beat defaults to the clip's loop_end (clamped to the sample).
        """
        import Live
        clip = self._resolve_clip(track_index, clip_index, view)
        if not getattr(clip, "is_audio_clip", False):
            raise ValueError("warp tempo only applies to audio clips")
        bpm = float(bpm)
        offset_s = float(offset_s or 0.0)
        if bpm <= 0:
            raise ValueError("bpm must be positive")
        if offset_s < 0:
            raise ValueError("offset_s must be >= 0 (the marker must sit inside the sample)")
        clip.warping = True
        sample_len_s = clip.sample_length / float(clip.sample_rate)
        anchor = float(anchor_beat) if anchor_beat is not None else float(clip.loop_end)
        max_beat = (sample_len_s - offset_s) * bpm / 60.0
        anchor = min(anchor, max_beat * 0.999)
        if anchor <= 0:
            raise ValueError("anchor beat falls outside the sample")
        before = self._warp_markers_of(clip)

        def add(beat, sec):
            # Live 11+ takes a Live.Clip.WarpMarker; keep a dict fallback in case
            # a build rejects the keyword constructor.
            try:
                marker = Live.Clip.WarpMarker(sample_time=sec, beat_time=beat)
            except Exception:
                marker = {"sample_time": sec, "beat_time": beat}
            clip.add_warp_marker(marker)

        # Add the far anchor first so the clip never drops to zero markers, then
        # clear everything else and re-seat beat 0 at the offset.
        #
        # warp_markers also lists Live's *shadow marker*: an automatic one 1/32
        # beat after the last real marker, which carries the tempo past the end.
        # Removing it raises "The shadow marker can't be deleted", and the first
        # version of this died there with beat 0 already gone. It is always the
        # last entry, and it follows the far anchor on its own, so leave it.
        far = (anchor, offset_s + anchor * 60.0 / bpm)
        # Re-running on a clip that already has this anchor must not try to add
        # a second marker on the same beat.
        existing = [m for m in clip.warp_markers if abs(m.beat_time - far[0]) <= 1e-6]
        if not existing:
            add(*far)
        elif abs(existing[0].sample_time - far[1]) > 1e-6:
            clip.remove_warp_marker(existing[0].beat_time)
            add(*far)
        current = list(clip.warp_markers)
        for m in current[:-1]:
            if abs(m.beat_time - far[0]) > 1e-6:
                clip.remove_warp_marker(m.beat_time)
        add(0.0, offset_s)

        after = self._warp_markers_of(clip)
        return {"name": clip.name, "bpm": bpm, "offset_s": offset_s,
                "anchor_beat": anchor, "before": before, "after": after}

    def _track_at(self, track_index):
        if track_index < 0 or track_index >= len(self._song.tracks):
            raise IndexError("Track index out of range")
        return self._song.tracks[track_index]

    def _track_or_master(self, track_index):
        """Like _track_at, but track_index == -1 means the master track.

        Whole-mix processing (glue/tape/vinyl) lives on the master, so the
        device commands need to reach it the same way load-master does.
        """
        if track_index == -1:
            return self._song.master_track
        return self._track_at(track_index)

    def _resolve_device(self, track_index, device_index):
        track = self._track_or_master(track_index)
        devices = track.devices
        if device_index < 0 or device_index >= len(devices):
            raise IndexError("Device index out of range (track has %d)" % len(devices))
        return track, devices[device_index]

    def _get_device_parameters(self, track_index, device_index):
        """List a device's parameters with their current and allowed values.

        The agent cannot hear, so it reads this to know what to turn and to
        confirm a change. Each parameter reports index, name, value, min, max
        and a human-readable display string.
        """
        try:
            track, device = self._resolve_device(track_index, device_index)
            params = []
            for i, p in enumerate(device.parameters):
                try:
                    disp = p.str_for_value(p.value)
                except Exception:
                    disp = str(p.value)
                params.append({
                    "index": i, "name": p.name, "value": p.value,
                    "min": p.min, "max": p.max, "display": disp,
                })
            return {"track": track.name, "device": device.name, "parameters": params}
        except Exception as e:
            self.log_message("Error reading device parameters: " + str(e))
            raise

    def _set_clip_envelope(self, track_index, clip_index, device_index, parameter, steps,
                           arrangement=False):
        """Replace a clip's automation envelope for one device parameter.

        `steps` is a list of [start, duration, value] in beats from the clip
        start; each becomes a flat segment (Envelope.insert_step). The old
        envelope for that parameter is cleared first, so re-running is safe.

        This is the route to Arrangement automation the Live API allows: a
        Session clip's device envelope becomes track automation when the clip is
        duplicated into the Arrangement (duplicate_clip_to_arrangement). With
        arrangement=True the envelope goes on an Arrangement clip instead, which
        Live may refuse for device parameters - the error says so.

        Returns the value read back at the middle of each step so the caller can
        check what Live actually stored.
        """
        try:
            track = self._track_at(track_index)
            if arrangement:
                clips = list(track.arrangement_clips)
                if clip_index < 0 or clip_index >= len(clips):
                    raise IndexError("Arrangement clip index out of range (track has %d)" % len(clips))
                clip = clips[clip_index]
            else:
                if clip_index < 0 or clip_index >= len(track.clip_slots):
                    raise IndexError("Clip index out of range")
                slot = track.clip_slots[clip_index]
                if not slot.has_clip:
                    raise Exception("No clip in slot " + str(clip_index))
                clip = slot.clip
            _, device = self._resolve_device(track_index, device_index)
            target = self._find_parameter(device, parameter)
            if not steps:
                raise ValueError("steps is empty")
            # Check every step before touching the clip, so a bad request
            # leaves the existing automation as it was.
            prepared = []
            for step in steps:
                if len(step) != 3:
                    raise ValueError("each step must be [start, duration, value], got %r" % (step,))
                start, duration, value = float(step[0]), float(step[1]), float(step[2])
                if any(x != x or x in (float("inf"), float("-inf")) for x in (start, duration, value)):
                    raise ValueError("step fields must be finite numbers, got %r" % (step,))
                if duration <= 0:
                    raise ValueError("step duration must be > 0, got %r" % (step,))
                prepared.append((start, duration, max(target.min, min(target.max, value))))
            try:
                clip.clear_envelope(target)
            except Exception:
                pass
            env = clip.automation_envelope(target)
            if env is None:
                env = clip.create_automation_envelope(target)
            if env is None:
                raise Exception("Live gave no envelope for '%s' on this clip" % target.name)
            for start, duration, v in prepared:
                env.insert_step(start, duration, v)
            readback = []
            for start, duration, _ in prepared:
                t = start + duration / 2.0
                got = env.value_at_time(t)
                try:
                    disp = target.str_for_value(got)
                except Exception:
                    disp = str(got)
                readback.append({"time": t, "value": got, "display": disp})
            return {"track": track.name, "clip": clip.name, "device": device.name,
                    "parameter": target.name, "steps": len(steps), "readback": readback,
                    "arrangement": bool(arrangement)}
        except Exception as e:
            self.log_message("Error setting clip envelope: " + str(e))
            raise

    def _find_parameter(self, device, parameter):
        """A device parameter by index (int or digit string) or exact name."""
        if isinstance(parameter, int) or (isinstance(parameter, str) and parameter.isdigit()):
            idx = int(parameter)
            if idx < 0 or idx >= len(device.parameters):
                raise IndexError("Parameter index out of range")
            return device.parameters[idx]
        for p in device.parameters:
            if p.name == parameter:
                return p
        raise ValueError("No parameter named '%s'" % parameter)

    def _set_device_parameter(self, track_index, device_index, parameter, value):
        """Set one device parameter to value. `parameter` is its index (int)
        or its name (str). The value is clamped to the parameter's range."""
        try:
            track, device = self._resolve_device(track_index, device_index)
            target = None
            if isinstance(parameter, int) or (isinstance(parameter, str) and parameter.isdigit()):
                idx = int(parameter)
                if idx < 0 or idx >= len(device.parameters):
                    raise IndexError("Parameter index out of range")
                target = device.parameters[idx]
            else:
                for p in device.parameters:
                    if p.name == parameter:
                        target = p
                        break
                if target is None:
                    raise ValueError("No parameter named '%s'" % parameter)
            if value is None:
                raise ValueError("value is required")
            v = max(target.min, min(target.max, float(value)))
            target.value = v
            try:
                disp = target.str_for_value(target.value)
            except Exception:
                disp = str(target.value)
            return {"track": track.name, "device": device.name,
                    "parameter": target.name, "value": target.value,
                    "display": disp, "clamped": v != float(value)}
        except Exception as e:
            self.log_message("Error setting device parameter: " + str(e))
            raise

    def _delete_device(self, track_index, device_index):
        """Remove a device from a track's (or the master's) chain."""
        try:
            track = self._track_or_master(track_index)
            if device_index < 0 or device_index >= len(track.devices):
                raise IndexError("Device index out of range")
            name = track.devices[device_index].name
            track.delete_device(device_index)
            return {"track": track.name, "deleted": name,
                    "device_count": len(track.devices)}
        except Exception as e:
            self.log_message("Error deleting device: " + str(e))
            raise

    def _resolve_clip(self, track_index, clip_index, view):
        """Return the clip at track/clip index in the given view.

        view="arrangement" reads track.arrangement_clips; "session" reads the
        clip in track.clip_slots[clip_index]. Raises IndexError when missing.
        """
        track = self._track_at(track_index)
        if view == "session":
            slots = track.clip_slots
            if clip_index < 0 or clip_index >= len(slots):
                raise IndexError("Session clip slot index out of range")
            slot = slots[clip_index]
            if not slot.has_clip:
                raise IndexError("No clip in that session slot")
            return slot.clip
        clips = track.arrangement_clips
        if clip_index < 0 or clip_index >= len(clips):
            raise IndexError("Arrangement clip index out of range")
        return clips[clip_index]

    def _set_track_mute(self, track_index, mute):
        """Mute or unmute a track."""
        try:
            track = self._track_at(track_index)
            track.mute = bool(mute)
            return {"name": track.name, "mute": track.mute}
        except Exception as e:
            self.log_message("Error setting track mute: " + str(e))
            raise

    def _set_track_solo(self, track_index, solo):
        """Solo or unsolo a track."""
        try:
            track = self._track_at(track_index)
            track.solo = bool(solo)
            return {"name": track.name, "solo": track.solo}
        except Exception as e:
            self.log_message("Error setting track solo: " + str(e))
            raise

    def _set_track_volume(self, track_index, value, db):
        """Set track volume, either as the raw 0-1 parameter or in dB.

        The Live API exposes the mixer volume as a DeviceParameter whose value
        is 0-1 on a non-linear curve (0.85 is roughly 0 dB); there is no dB
        setter. But str_for_value() reports the dB the user sees, and the curve
        is monotonic, so a bisection converges on the exact displayed value.
        """
        try:
            if db is not None and value is not None:
                raise Exception("Pass either db or value, not both")
            # With neither, the reply would echo the current level as if a set
            # had happened; a direct socket client could not tell the difference.
            if db is None and value is None:
                raise Exception("Pass db or value to set the level")
            track = self._track_at(track_index)
            param = track.mixer_device.volume
            clamped = False
            if db is not None:
                param.value, clamped = solve_for_db(
                    float(db), param.min, param.max,
                    lambda v: parse_display_db(param.str_for_value(v)))
            elif value is not None:
                param.value = max(param.min, min(param.max, float(value)))
            return {"name": track.name, "value": param.value,
                    "display": param.str_for_value(param.value),
                    "clamped": clamped}
        except Exception as e:
            self.log_message("Error setting track volume: " + str(e))
            raise

    def _set_track_pan(self, track_index, pan):
        """Set track panning, -1 (hard left) .. 1 (hard right); 0 is centre."""
        try:
            track = self._track_at(track_index)
            param = track.mixer_device.panning
            param.value = max(param.min, min(param.max, float(pan)))
            return {"name": track.name, "value": param.value,
                    "display": param.str_for_value(param.value)}
        except Exception as e:
            self.log_message("Error setting track pan: " + str(e))
            raise

    def _set_track_send(self, track_index, send_index, value, db):
        """Set a track's send to a return track, as raw 0-1 or in dB.

        Sends are DeviceParameters on the same kind of non-linear curve as the
        volume fader, so the dB path reuses the display bisection.
        """
        try:
            if db is not None and value is not None:
                raise Exception("Pass either db or value, not both")
            # With neither, the reply would echo the current level as if a set
            # had happened; a direct socket client could not tell the difference.
            if db is None and value is None:
                raise Exception("Pass db or value to set the level")
            track = self._track_at(track_index)
            sends = track.mixer_device.sends
            if send_index < 0 or send_index >= len(sends):
                raise IndexError("Send index out of range (track has %d)" % len(sends))
            param = sends[send_index]
            clamped = False
            if db is not None:
                param.value, clamped = solve_for_db(
                    float(db), param.min, param.max,
                    lambda v: parse_display_db(param.str_for_value(v)))
            elif value is not None:
                param.value = max(param.min, min(param.max, float(value)))
            returns = self._song.return_tracks
            return {"name": track.name,
                    "return": returns[send_index].name if send_index < len(returns) else None,
                    "value": param.value, "display": param.str_for_value(param.value),
                    "clamped": clamped}
        except Exception as e:
            self.log_message("Error setting track send: " + str(e))
            raise

    def _delete_track(self, track_index):
        """Delete a track by index."""
        try:
            track = self._track_at(track_index)
            name = track.name
            self._song.delete_track(track_index)
            return {"deleted": name, "track_count": len(self._song.tracks)}
        except Exception as e:
            self.log_message("Error deleting track: " + str(e))
            raise

    def _duplicate_clip_to_arrangement(self, track_index, clip_index, start_time):
        """Copy a Session clip into the Arrangement at start_time (in beats).

        The Live API cannot create Arrangement clips from scratch; duplicating an
        existing Session clip is the supported route.
        """
        try:
            track = self._track_at(track_index)
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            slot = track.clip_slots[clip_index]
            if not slot.has_clip:
                raise Exception("No clip in slot " + str(clip_index))
            if not hasattr(track, "duplicate_clip_to_arrangement"):
                raise Exception("This Live version has no duplicate_clip_to_arrangement")
            track.duplicate_clip_to_arrangement(slot.clip, float(start_time))
            return {"name": track.name, "clip": slot.clip.name,
                    "start_time": float(start_time)}
        except Exception as e:
            self.log_message("Error duplicating clip to arrangement: " + str(e))
            raise

    def _get_clip_notes(self, track_index, clip_index):
        """Read the notes back out of a Session clip, for verification."""
        try:
            track = self._track_at(track_index)
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            slot = track.clip_slots[clip_index]
            if not slot.has_clip:
                raise Exception("No clip in slot " + str(clip_index))
            clip = slot.clip
            if not clip.is_midi_clip:
                raise Exception("Clip is audio, not MIDI - it has no notes")
            notes = clip.get_notes(0, 0, clip.length, 128)
            return {"name": clip.name, "length": clip.length,
                    "notes": [{"pitch": n[0], "start_time": n[1], "duration": n[2],
                               "velocity": n[3], "mute": n[4]} for n in notes]}
        except Exception as e:
            self.log_message("Error reading clip notes: " + str(e))
            raise

    def _set_track_name(self, track_index, name):
        """Set the name of a track"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            # Set the name
            track = self._song.tracks[track_index]
            track.name = name
            
            result = {
                "name": track.name
            }
            return result
        except Exception as e:
            self.log_message("Error setting track name: " + str(e))
            raise
    
    def _create_clip(self, track_index, clip_index, length):
        """Create a new MIDI clip in the specified track and clip slot"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            # Check if the clip slot already has a clip
            if clip_slot.has_clip:
                raise Exception("Clip slot already has a clip")
            
            # Create the clip
            clip_slot.create_clip(length)
            
            result = {
                "name": clip_slot.clip.name,
                "length": clip_slot.clip.length
            }
            return result
        except Exception as e:
            self.log_message("Error creating clip: " + str(e))
            raise
    
    def _add_notes_to_clip(self, track_index, clip_index, notes):
        """Add MIDI notes to a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            if not clip_slot.has_clip:
                raise Exception("No clip in slot")
            
            clip = clip_slot.clip
            
            # Convert note data to Live's format
            live_notes = []
            for note in notes:
                pitch = note.get("pitch", 60)
                start_time = note.get("start_time", 0.0)
                duration = note.get("duration", 0.25)
                velocity = note.get("velocity", 100)
                mute = note.get("mute", False)
                
                live_notes.append((pitch, start_time, duration, velocity, mute))
            
            # Add the notes
            clip.set_notes(tuple(live_notes))
            
            result = {
                "note_count": len(notes)
            }
            return result
        except Exception as e:
            self.log_message("Error adding notes to clip: " + str(e))
            raise
    
    def _set_clip_name(self, track_index, clip_index, name):
        """Set the name of a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            if not clip_slot.has_clip:
                raise Exception("No clip in slot")
            
            clip = clip_slot.clip
            clip.name = name
            
            result = {
                "name": clip.name
            }
            return result
        except Exception as e:
            self.log_message("Error setting clip name: " + str(e))
            raise
    
    def _set_tempo(self, tempo):
        """Set the tempo of the session"""
        try:
            self._song.tempo = tempo
            
            result = {
                "tempo": self._song.tempo
            }
            return result
        except Exception as e:
            self.log_message("Error setting tempo: " + str(e))
            raise
    
    def _fire_clip(self, track_index, clip_index):
        """Fire a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            if not clip_slot.has_clip:
                raise Exception("No clip in slot")
            
            clip_slot.fire()
            
            result = {
                "fired": True
            }
            return result
        except Exception as e:
            self.log_message("Error firing clip: " + str(e))
            raise
    
    def _stop_clip(self, track_index, clip_index):
        """Stop a clip"""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            
            track = self._song.tracks[track_index]
            
            if clip_index < 0 or clip_index >= len(track.clip_slots):
                raise IndexError("Clip index out of range")
            
            clip_slot = track.clip_slots[clip_index]
            
            clip_slot.stop()
            
            result = {
                "stopped": True
            }
            return result
        except Exception as e:
            self.log_message("Error stopping clip: " + str(e))
            raise
    
    
    def _start_playback(self):
        """Start playing the session"""
        try:
            self._song.start_playing()
            
            result = {
                "playing": self._song.is_playing
            }
            return result
        except Exception as e:
            self.log_message("Error starting playback: " + str(e))
            raise
    
    def _stop_playback(self):
        """Stop playing the session"""
        try:
            self._song.stop_playing()
            
            result = {
                "playing": self._song.is_playing
            }
            return result
        except Exception as e:
            self.log_message("Error stopping playback: " + str(e))
            raise
    
    def _get_browser_item(self, uri, path):
        """Get a browser item by URI or path"""
        try:
            # Access the application's browser instance instead of creating a new one
            app = self.application()
            if not app:
                raise RuntimeError("Could not access Live application")
                
            result = {
                "uri": uri,
                "path": path,
                "found": False
            }
            
            # Try to find by URI first if provided
            if uri:
                item = self._find_browser_item_by_uri(app.browser, uri)
                if item:
                    result["found"] = True
                    result["item"] = {
                        "name": item.name,
                        "is_folder": item.is_folder,
                        "is_device": item.is_device,
                        "is_loadable": item.is_loadable,
                        "uri": item.uri
                    }
                    return result
            
            # If URI not provided or not found, try by path
            if path:
                # Parse the path and navigate to the specified item
                path_parts = path.split("/")
                
                # Determine the root based on the first part
                current_item = None
                if path_parts[0].lower() == "nstruments":
                    current_item = app.browser.instruments
                elif path_parts[0].lower() == "sounds":
                    current_item = app.browser.sounds
                elif path_parts[0].lower() == "drums":
                    current_item = app.browser.drums
                elif path_parts[0].lower() == "audio_effects":
                    current_item = app.browser.audio_effects
                elif path_parts[0].lower() == "midi_effects":
                    current_item = app.browser.midi_effects
                else:
                    # Default to instruments if not specified
                    current_item = app.browser.instruments
                    # Don't skip the first part in this case
                    path_parts = ["instruments"] + path_parts
                
                # Navigate through the path
                for i in range(1, len(path_parts)):
                    part = path_parts[i]
                    if not part:  # Skip empty parts
                        continue
                    
                    found = False
                    for child in current_item.children:
                        if child.name.lower() == part.lower():
                            current_item = child
                            found = True
                            break
                    
                    if not found:
                        result["error"] = "Path part '{0}' not found".format(part)
                        return result
                
                # Found the item
                result["found"] = True
                result["item"] = {
                    "name": current_item.name,
                    "is_folder": current_item.is_folder,
                    "is_device": current_item.is_device,
                    "is_loadable": current_item.is_loadable,
                    "uri": current_item.uri
                }
            
            return result
        except Exception as e:
            self.log_message("Error getting browser item: " + str(e))
            self.log_message(traceback.format_exc())
            raise   
    
    
    
    def _load_browser_item(self, track_index, item_uri):
        """Load a browser item onto a track by its URI.

        track_index == -1 targets the master track, so whole-mix processing
        (glue, tape, vinyl) can be loaded there. The master cannot hold
        instruments — Live silently ignores those — but audio effects load.
        """
        try:
            if track_index == -1:
                track = self._song.master_track
            elif 0 <= track_index < len(self._song.tracks):
                track = self._song.tracks[track_index]
            else:
                raise IndexError("Track index out of range")

            # Access the application's browser instance instead of creating a new one
            app = self.application()
            
            # Find the browser item by URI
            item = self._find_browser_item_by_uri(app.browser, item_uri)
            
            if not item:
                raise ValueError("Browser item with URI '{0}' not found".format(item_uri))
            
            # Select the track
            self._song.view.selected_track = track
            
            # Load the item
            app.browser.load_item(item)
            
            result = {
                "loaded": True,
                "item_name": item.name,
                "track_name": track.name,
                "uri": item_uri
            }
            return result
        except Exception as e:
            self.log_message("Error loading browser item: {0}".format(str(e)))
            self.log_message(traceback.format_exc())
            raise

    def _load_browser_item_to_slot(self, track_index, clip_index, item_uri):
        """Load a browser item onto a specific Session View clip slot."""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")
            if clip_index < 0 or clip_index >= len(self._song.scenes):
                raise IndexError("Clip index out of range")

            track = self._song.tracks[track_index]
            clip_slot = track.clip_slots[clip_index]
            if clip_slot.has_clip:
                raise Exception("Clip slot already has a clip")

            app = self.application()
            item = self._find_browser_item_by_uri(app.browser, item_uri)
            if not item:
                raise ValueError("Browser item with URI '{0}' not found".format(item_uri))

            self._song.view.selected_track = track
            self._song.view.selected_scene = self._song.scenes[clip_index]
            app.browser.load_item(item)

            result = {
                "loaded": True,
                "item_name": item.name,
                "track_name": track.name,
                "clip_index": clip_index,
                "uri": item_uri
            }
            return result
        except Exception as e:
            self.log_message("Error loading browser item to slot: {0}".format(str(e)))
            self.log_message(traceback.format_exc())
            raise

    def _load_browser_item_to_arrangement(self, track_index, start_time, item_uri="", file_path=""):
        """Load an audio file or browser item into Arrangement View at the requested beat."""
        try:
            if track_index < 0 or track_index >= len(self._song.tracks):
                raise IndexError("Track index out of range")

            track = self._song.tracks[track_index]
            app = self.application()

            try:
                app.view.show_view("Arranger")
            except Exception:
                pass

            self._song.view.selected_track = track
            self._song.current_song_time = float(start_time)
            before_count = len(track.arrangement_clips)

            item_name = item_uri or file_path
            if file_path:
                track.create_audio_clip(file_path, float(start_time))
                item_name = file_path.split("/")[-1]
            else:
                item = self._find_browser_item_by_uri(app.browser, item_uri)
                if not item:
                    raise ValueError("Browser item with URI '{0}' not found".format(item_uri))
                app.browser.load_item(item)
                item_name = item.name

            after_count = len(track.arrangement_clips)
            if after_count <= before_count:
                raise RuntimeError("Arrangement clip was not created")

            result = {
                "loaded": True,
                "item_name": item_name,
                "track_name": track.name,
                "start_time": float(start_time),
                "arrangement_clip_count": after_count,
                "uri": item_uri,
                "file_path": file_path
            }
            return result
        except Exception as e:
            self.log_message("Error loading browser item to arrangement: {0}".format(str(e)))
            self.log_message(traceback.format_exc())
            raise
    
    def _find_browser_item_by_uri(self, browser_or_item, uri, max_depth=10, current_depth=0):
        """Find a browser item by its URI"""
        try:
            # Check if this is the item we're looking for
            if hasattr(browser_or_item, 'uri') and browser_or_item.uri == uri:
                return browser_or_item
            
            # Stop recursion if we've reached max depth
            if current_depth >= max_depth:
                return None
            
            # Check if this is a browser with root categories
            if hasattr(browser_or_item, 'instruments'):
                categories = []
                for attr in [
                    'instruments',
                    'sounds',
                    'drums',
                    'audio_effects',
                    'midi_effects',
                    'clips',
                    'current_project',
                    'max_for_live',
                    'packs',
                    'plugins',
                    'samples',
                    'user_library',
                    'user_folders',
                ]:
                    if hasattr(browser_or_item, attr):
                        value = getattr(browser_or_item, attr)
                        if isinstance(value, (list, tuple)):
                            categories.extend(value)
                        else:
                            categories.append(value)
                
                for category in categories:
                    item = self._find_browser_item_by_uri(category, uri, max_depth, current_depth + 1)
                    if item:
                        return item
                
                return None
            
            # Check if this item has children
            if hasattr(browser_or_item, 'children') and browser_or_item.children:
                for child in browser_or_item.children:
                    item = self._find_browser_item_by_uri(child, uri, max_depth, current_depth + 1)
                    if item:
                        return item
            
            return None
        except Exception as e:
            self.log_message("Error finding browser item by URI: {0}".format(str(e)))
            return None
    
    # Helper methods
    
    def _get_device_type(self, device):
        """Get the type of a device"""
        try:
            # Simple heuristic - in a real implementation you'd look at the device class
            if device.can_have_drum_pads:
                return "drum_machine"
            elif device.can_have_chains:
                return "rack"
            elif "instrument" in device.class_display_name.lower():
                return "instrument"
            elif "audio_effect" in device.class_name.lower():
                return "audio_effect"
            elif "midi_effect" in device.class_name.lower():
                return "midi_effect"
            else:
                return "unknown"
        except:
            return "unknown"
    
    def get_browser_tree(self, category_type="all"):
        """
        Get a simplified tree of browser categories.
        
        Args:
            category_type: Type of categories to get ('all', 'instruments', 'sounds', etc.)
            
        Returns:
            Dictionary with the browser tree structure
        """
        try:
            # Access the application's browser instance instead of creating a new one
            app = self.application()
            if not app:
                raise RuntimeError("Could not access Live application")
                
            # Check if browser is available
            if not hasattr(app, 'browser') or app.browser is None:
                raise RuntimeError("Browser is not available in the Live application")
            
            # Log available browser attributes to help diagnose issues
            browser_attrs = [attr for attr in dir(app.browser) if not attr.startswith('_')]
            self.log_message("Available browser attributes: {0}".format(browser_attrs))
            
            result = {
                "type": category_type,
                "categories": [],
                "available_categories": browser_attrs
            }
            
            # Helper function to process a browser item and its children
            def process_item(item, depth=0):
                if not item:
                    return None
                
                result = {
                    "name": item.name if hasattr(item, 'name') else "Unknown",
                    "is_folder": hasattr(item, 'children') and bool(item.children),
                    "is_device": hasattr(item, 'is_device') and item.is_device,
                    "is_loadable": hasattr(item, 'is_loadable') and item.is_loadable,
                    "uri": item.uri if hasattr(item, 'uri') else None,
                    "children": []
                }
                
                
                return result
            
            # Process based on category type and available attributes
            if (category_type == "all" or category_type == "instruments") and hasattr(app.browser, 'instruments'):
                try:
                    instruments = process_item(app.browser.instruments)
                    if instruments:
                        instruments["name"] = "Instruments"  # Ensure consistent naming
                        result["categories"].append(instruments)
                except Exception as e:
                    self.log_message("Error processing instruments: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "sounds") and hasattr(app.browser, 'sounds'):
                try:
                    sounds = process_item(app.browser.sounds)
                    if sounds:
                        sounds["name"] = "Sounds"  # Ensure consistent naming
                        result["categories"].append(sounds)
                except Exception as e:
                    self.log_message("Error processing sounds: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "drums") and hasattr(app.browser, 'drums'):
                try:
                    drums = process_item(app.browser.drums)
                    if drums:
                        drums["name"] = "Drums"  # Ensure consistent naming
                        result["categories"].append(drums)
                except Exception as e:
                    self.log_message("Error processing drums: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "audio_effects") and hasattr(app.browser, 'audio_effects'):
                try:
                    audio_effects = process_item(app.browser.audio_effects)
                    if audio_effects:
                        audio_effects["name"] = "Audio Effects"  # Ensure consistent naming
                        result["categories"].append(audio_effects)
                except Exception as e:
                    self.log_message("Error processing audio_effects: {0}".format(str(e)))
            
            if (category_type == "all" or category_type == "midi_effects") and hasattr(app.browser, 'midi_effects'):
                try:
                    midi_effects = process_item(app.browser.midi_effects)
                    if midi_effects:
                        midi_effects["name"] = "MIDI Effects"
                        result["categories"].append(midi_effects)
                except Exception as e:
                    self.log_message("Error processing midi_effects: {0}".format(str(e)))
            
            # Try to process other potentially available categories
            for attr in browser_attrs:
                if attr not in ['instruments', 'sounds', 'drums', 'audio_effects', 'midi_effects'] and \
                   (category_type == "all" or category_type == attr):
                    try:
                        item = getattr(app.browser, attr)
                        if hasattr(item, 'children') or hasattr(item, 'name'):
                            category = process_item(item)
                            if category:
                                category["name"] = attr.capitalize()
                                result["categories"].append(category)
                    except Exception as e:
                        self.log_message("Error processing {0}: {1}".format(attr, str(e)))
            
            self.log_message("Browser tree generated for {0} with {1} root categories".format(
                category_type, len(result['categories'])))
            return result
            
        except Exception as e:
            self.log_message("Error getting browser tree: {0}".format(str(e)))
            self.log_message(traceback.format_exc())
            raise
    
    def get_browser_items_at_path(self, path):
        """
        Get browser items at a specific path.
        
        Args:
            path: Path in the format "category/folder/subfolder"
                 where category is one of: instruments, sounds, drums, audio_effects, midi_effects
                 or any other available browser category
                 
        Returns:
            Dictionary with items at the specified path
        """
        try:
            # Access the application's browser instance instead of creating a new one
            app = self.application()
            if not app:
                raise RuntimeError("Could not access Live application")
                
            # Check if browser is available
            if not hasattr(app, 'browser') or app.browser is None:
                raise RuntimeError("Browser is not available in the Live application")
            
            # Log available browser attributes to help diagnose issues
            browser_attrs = [attr for attr in dir(app.browser) if not attr.startswith('_')]
            self.log_message("Available browser attributes: {0}".format(browser_attrs))
                
            # Parse the path
            path_parts = path.split("/")
            if not path_parts:
                raise ValueError("Invalid path")
            
            # Determine the root category
            root_category = path_parts[0].lower()
            current_item = None
            
            # Check standard categories first
            if root_category == "instruments" and hasattr(app.browser, 'instruments'):
                current_item = app.browser.instruments
            elif root_category == "sounds" and hasattr(app.browser, 'sounds'):
                current_item = app.browser.sounds
            elif root_category == "drums" and hasattr(app.browser, 'drums'):
                current_item = app.browser.drums
            elif root_category == "audio_effects" and hasattr(app.browser, 'audio_effects'):
                current_item = app.browser.audio_effects
            elif root_category == "midi_effects" and hasattr(app.browser, 'midi_effects'):
                current_item = app.browser.midi_effects
            else:
                # Try to find the category in other browser attributes
                found = False
                for attr in browser_attrs:
                    if attr.lower() == root_category:
                        try:
                            current_item = getattr(app.browser, attr)
                            found = True
                            break
                        except Exception as e:
                            self.log_message("Error accessing browser attribute {0}: {1}".format(attr, str(e)))
                
                if not found:
                    # If we still haven't found the category, return available categories
                    return {
                        "path": path,
                        "error": "Unknown or unavailable category: {0}".format(root_category),
                        "available_categories": browser_attrs,
                        "items": []
                    }
            
            # Navigate through the path
            for i in range(1, len(path_parts)):
                part = path_parts[i]
                if not part:  # Skip empty parts
                    continue
                
                if not hasattr(current_item, 'children'):
                    return {
                        "path": path,
                        "error": "Item at '{0}' has no children".format('/'.join(path_parts[:i])),
                        "items": []
                    }
                
                found = False
                for child in current_item.children:
                    if hasattr(child, 'name') and child.name.lower() == part.lower():
                        current_item = child
                        found = True
                        break
                
                if not found:
                    return {
                        "path": path,
                        "error": "Path part '{0}' not found".format(part),
                        "items": []
                    }
            
            # Get items at the current path
            items = []
            if hasattr(current_item, 'children'):
                for child in current_item.children:
                    item_info = {
                        "name": child.name if hasattr(child, 'name') else "Unknown",
                        "is_folder": hasattr(child, 'children') and bool(child.children),
                        "is_device": hasattr(child, 'is_device') and child.is_device,
                        "is_loadable": hasattr(child, 'is_loadable') and child.is_loadable,
                        "uri": child.uri if hasattr(child, 'uri') else None
                    }
                    items.append(item_info)
            
            result = {
                "path": path,
                "name": current_item.name if hasattr(current_item, 'name') else "Unknown",
                "uri": current_item.uri if hasattr(current_item, 'uri') else None,
                "is_folder": hasattr(current_item, 'children') and bool(current_item.children),
                "is_device": hasattr(current_item, 'is_device') and current_item.is_device,
                "is_loadable": hasattr(current_item, 'is_loadable') and current_item.is_loadable,
                "items": items
            }
            
            self.log_message("Retrieved {0} items at path: {1}".format(len(items), path))
            return result
            
        except Exception as e:
            self.log_message("Error getting browser items at path: {0}".format(str(e)))
            self.log_message(traceback.format_exc())
            raise
