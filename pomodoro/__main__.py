#!/usr/bin/env python3
"""
lofi-pomodoro.py
----------------
CLI Pomodoro timer that plays lo-fi tracks, lets you press **s** to skip
to the next song, and beeps between phases.

Dependencies:
  pip install rich pygame
"""

import argparse
from contextlib import contextmanager
import os
import queue
import random
import sys
import tempfile
import threading
import time
import array
import math

from rich.progress import Progress, TextColumn, BarColumn, TimeRemainingColumn
import pygame
from platformdirs import user_state_path

from pomodoro.playlist_cache import ensure_default_playlist

# Global variables
SUPPORTED_AUDIO_EXTENSIONS = (".mp3", ".wav", ".ogg")

# Break sound options mapping
BREAK_SOUND_OPTIONS = {
    "rain": "rain.mp3",
    "fireplace": "fireplace.mp3",
    "wind": "wind.mp3",
    "soft-wind": "soft-wind.mp3",
    "random": None,  # Placeholder for random sound
}

# Ignored songs file
IGNORED_SONGS_FILE = ".ignored_songs"
MPG123_EMPTY_COMMENT_WARNING = b"No comment text / valid description?"
_NATIVE_STDERR_LOCK = threading.Lock()


@contextmanager
def filter_empty_id3_comment_warning():
    """Hide the known mpg123 ID3 warning while preserving other native stderr."""
    with _NATIVE_STDERR_LOCK, tempfile.TemporaryFile() as captured_stderr:
        sys.stderr.flush()
        original_stderr = os.dup(2)
        try:
            os.dup2(captured_stderr.fileno(), 2)
            yield
        finally:
            sys.stderr.flush()
            os.dup2(original_stderr, 2)
            os.close(original_stderr)

            captured_stderr.seek(0)
            for line in captured_stderr:
                if MPG123_EMPTY_COMMENT_WARNING not in line:
                    os.write(2, line)


# --------------------------------------------------------------------------- #
#                               FILE HELPERS                                  #
# --------------------------------------------------------------------------- #
def get_break_sound(break_sound_option: str | None = None) -> str | None:
    """
    Return path to the break sound based on the option or custom path.

    Args:
        break_sound_option: Either a predefined option name, a custom path, or None for default

    Returns:
        Path to the break sound file or None if not found
    """
    project_root = os.path.dirname(os.path.abspath(__file__))
    break_sounds_dir = os.path.join(project_root, "break-sounds")

    # If no option provided, use default (random)
    if break_sound_option is None:
        break_sound_option = "random"

    # Check if the option is a custom path (has audio extension)
    if any(
        break_sound_option.lower().endswith(ext) for ext in SUPPORTED_AUDIO_EXTENSIONS
    ):
        # If it's an absolute path, use it directly
        if os.path.isabs(break_sound_option):
            return break_sound_option if os.path.exists(break_sound_option) else None
        # Otherwise, look in the break-sounds directory
        sound_path = os.path.join(break_sounds_dir, break_sound_option)
        return sound_path if os.path.exists(sound_path) else None

    # Handle predefined options
    if break_sound_option in BREAK_SOUND_OPTIONS:
        if break_sound_option == "random":
            # Select a random break sound from available options
            available_options = [
                opt for opt in BREAK_SOUND_OPTIONS.keys() if opt != "random"
            ]
            if available_options:
                random_option = random.choice(available_options)
                sound_path = os.path.join(
                    break_sounds_dir, BREAK_SOUND_OPTIONS[random_option]
                )
                return sound_path if os.path.exists(sound_path) else None
            else:
                return None
        else:
            sound_path = os.path.join(
                break_sounds_dir, BREAK_SOUND_OPTIONS[break_sound_option]
            )
            return sound_path if os.path.exists(sound_path) else None

    return None


def load_music_files(folder: str) -> list[str]:
    """Return a list of audio files in *folder* (mp3/wav/ogg), excluding ignored songs."""
    if not os.path.isdir(folder):
        print(f"[!] Music folder not found: {folder}")
        return []

    all_tracks = [
        os.path.join(root, f)
        for root, _, files in os.walk(folder)
        for f in files
        if f.lower().endswith(SUPPORTED_AUDIO_EXTENSIONS)
    ]
    if not all_tracks:
        print(f"[!] No audio files in: {folder}")
        return []

    # Filter out ignored songs
    ignored_songs = load_ignored_songs()
    filtered_tracks = [track for track in all_tracks if track not in ignored_songs]

    ignored_count = len(all_tracks) - len(filtered_tracks)
    if ignored_count > 0:
        print(f"[+] Found {len(all_tracks)} tracks in: {folder} ({ignored_count} ignored)")
    else:
        print(f"[+] Found {len(all_tracks)} tracks in: {folder}")

    return filtered_tracks


def get_default_playlist() -> list[str]:
    """Load the default tracks from the per-user cache, downloading on first use."""
    try:
        return load_music_files(str(ensure_default_playlist()))
    except RuntimeError as e:
        print(f"[!] {e}")
        return []


def get_ignored_songs_file_path() -> str:
    """Get a writable per-user path for the ignored songs list."""
    state_dir = user_state_path("lofi-pomodoro")
    os.makedirs(state_dir, exist_ok=True)
    return os.path.join(state_dir, IGNORED_SONGS_FILE)


def load_ignored_songs() -> set[str]:
    """Load the set of ignored song paths from the hidden file."""
    ignored_file = get_ignored_songs_file_path()
    ignored_songs = set()

    if os.path.exists(ignored_file):
        try:
            with open(ignored_file, "r", encoding="utf-8") as f:
                for line in f:
                    song_path = line.strip()
                    if song_path:  # Skip empty lines
                        ignored_songs.add(song_path)
        except Exception as e:
            print(f"[!] Couldn't read ignored songs file: {e}")

    return ignored_songs


def add_to_ignored_songs(song_path: str) -> None:
    """Add a song path to the ignored songs file."""
    ignored_file = get_ignored_songs_file_path()

    try:
        with open(ignored_file, "a", encoding="utf-8") as f:
            f.write(f"{song_path}\n")
        print(f"🎵 Song ignored: {os.path.basename(song_path)}")
    except Exception as e:
        print(f"[!] Couldn't write to ignored songs file: {e}")


def reset_ignored_songs() -> None:
    """Delete the ignored songs file."""
    ignored_file = get_ignored_songs_file_path()

    if os.path.exists(ignored_file):
        try:
            os.remove(ignored_file)
            print("✅ Ignored songs list reset")
        except Exception as e:
            print(f"[!] Couldn't delete ignored songs file: {e}")
    else:
        print("ℹ️  No ignored songs file found")


# --------------------------------------------------------------------------- #
#                              AUDIO THREAD                                   #
# --------------------------------------------------------------------------- #
def music_player_loop(
    playlist: list[str],
    control_queue: queue.Queue,
    loop_forever: bool = False,
    stop_event: threading.Event | None = None,
):
    """
    Continuously play random tracks.  Reacts to commands from *control_queue*:
        - "skip" → stop current track and play the next
        - "toggle_pause" → pause/unpause playback
        - "ignore" → add current track to ignored songs list
    Exits when *stop_event* is set.
    """
    if not playlist:
        return

    pygame.mixer.init()
    played: set[str] = set()

    while not (stop_event and stop_event.is_set()):
        # Reset list if all songs played and we want endless music
        if not playlist:
            break
        if len(played) == len(playlist):
            if loop_forever:
                played.clear()
                print("\n🔄  Playlist finished, starting over …")
            else:
                break

        track = random.choice([t for t in playlist if t not in played])
        played.add(track)

        print(f"\n🎵  Now playing: {os.path.basename(track)}")
        try:
            with filter_empty_id3_comment_warning():
                pygame.mixer.music.load(track)
            pygame.mixer.music.play()
        except Exception as exc:  # noqa: BLE001
            print(f"[!] Couldn't play {track}: {exc}")
            time.sleep(1)
            continue

        # Wait until song ends, is skipped, is paused/unpaused, or is ignored
        paused = False
        while (pygame.mixer.music.get_busy() or paused) and not (stop_event and stop_event.is_set()):
            try:
                cmd = control_queue.get_nowait()
                if cmd is True or cmd == "skip":
                    pygame.mixer.music.stop()
                    paused = False
                    break
                elif cmd == "toggle_pause":
                    if paused:
                        pygame.mixer.music.unpause()
                        paused = False
                    else:
                        pygame.mixer.music.pause()
                        paused = True
                elif cmd == "ignore":
                    add_to_ignored_songs(track)
                    pygame.mixer.music.stop()
                    paused = False
                    break
                elif cmd == "quit":
                    pygame.mixer.music.stop()
                    return
            except queue.Empty:
                pass
            time.sleep(0.2)

    pygame.mixer.music.stop()


# --------------------------------------------------------------------------- #
#                           CROSS-PLATFORM KEY LISTENER                       #
# --------------------------------------------------------------------------- #
def start_key_listener(
    queues: list[queue.Queue],
    stop_event: threading.Event,
) -> threading.Thread:
    """
    Background thread reading a single keystroke.

    Press **S** to skip, **P** to pause/unpause, **I** to ignore song, **A** to add time
    (extends work phase) or abort break (during break phase).
    Uses only std-lib (termios/tty on POSIX or msvcrt on Windows).
    """

    def _stdin_worker_posix() -> None:  # Unix, macOS, Linux
        import select
        import termios
        import tty

        try:
            fd = sys.stdin.fileno()
            if not os.isatty(fd):
                print("[!] Keyboard shortcuts require an interactive terminal.", file=sys.stderr)
                return
            old_attrs = termios.tcgetattr(fd)
            tty.setcbreak(fd)  # cbreak mode – no Enter needed
        except (AttributeError, OSError, ValueError, termios.error) as exc:
            print(f"[!] Could not start keyboard listener: {exc}", file=sys.stderr)
            return

        try:
            while not stop_event.is_set():
                r, _, _ = select.select([fd], [], [], 0.1)
                if r:
                    # select() watches the OS descriptor, not Python's buffered
                    # text stream. Read directly so queued keystrokes aren't stranded.
                    raw = os.read(fd, 1)
                    if not raw:
                        break
                    ch = raw.decode("ascii", errors="ignore")
                    if ch.lower() == "s":
                        for q in queues:
                            q.put("skip")
                    elif ch.lower() == "p":
                        for q in queues:
                            q.put("toggle_pause")
                    elif ch.lower() == "i":
                        for q in queues:
                            q.put("ignore")
                    elif ch.lower() == "a":
                        for q in queues:
                            q.put("extend")
                    elif ch.lower() == "q":
                        for q in queues:
                            q.put("quit")
                        stop_event.set()
                        break
        except (OSError, ValueError, termios.error) as exc:
            print(f"[!] Keyboard listener stopped: {exc}", file=sys.stderr)
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_attrs)

    def _stdin_worker_windows() -> None:  # Windows
        import msvcrt

        while not stop_event.is_set():
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch.lower() == "s":
                    for q in queues:
                        q.put("skip")
                elif ch.lower() == "p":
                    for q in queues:
                        q.put("toggle_pause")
                elif ch.lower() == "i":
                    for q in queues:
                        q.put("ignore")
                elif ch.lower() == "a":
                    for q in queues:
                        q.put("extend")
                elif ch.lower() == "q":
                    for q in queues:
                        q.put("quit")
                    stop_event.set()
                    break
            time.sleep(0.1)

    worker = _stdin_worker_windows if os.name == "nt" else _stdin_worker_posix
    listener = threading.Thread(target=worker, daemon=True)
    listener.start()
    return listener


# --------------------------------------------------------------------------- #
#                            TIMER / STATE MACHINE                            #
# --------------------------------------------------------------------------- #
def beep() -> None:
    """Generate a beep sound using pygame - more reliable than terminal bell."""
    try:
        # Initialize pygame mixer if not already done
        if not pygame.mixer.get_init():
            pygame.mixer.init()

        # Generate a simple sine wave beep
        sample_rate = 44100
        duration = 0.3  # seconds
        frequency = 800  # Hz

        # Generate sine wave as signed 16-bit samples (no numpy needed)
        samples = int(sample_rate * duration)
        wave = array.array(
            "h",
            (int(16383 * math.sin(2 * math.pi * frequency * i / sample_rate)) for i in range(samples)),
        )
        sound = pygame.sndarray.make_sound(wave)
        sound.play()

        # Small delay to ensure sound plays
        time.sleep(0.1)

    except Exception:
        # Fallback to terminal bell if pygame fails
        print("\a", end="", flush=True)


class QuitSession(Exception):
    pass


def run_phase(
    label: str,
    seconds: int,
    timer_queue: queue.Queue,
    extend_sec: int = 0,
    abort_on_extend: bool = False,
) -> bool:
    """
    Render a progress bar for *seconds*.

    - extend_sec > 0: 'a' adds that many seconds to work phases.
    - abort_on_extend=True: 'a' during break immediately exits the phase (returns False).

    Returns True on normal completion, False if aborted early via 'a'.
    """
    with Progress(
        TextColumn(f"[bold]{label}"),
        BarColumn(),
        TextColumn("[cyan]{task.description}"),
    ) as prog:
        task = prog.add_task(f"0:{seconds // 60:02d}:{seconds % 60:02d}", total=seconds)
        pause_start: float | None = None
        total_paused_time = 0.0
        start_time = time.monotonic()

        while True:
            try:
                # Wake immediately for keyboard commands, even while paused.
                cmd = timer_queue.get(timeout=0.1)
            except queue.Empty:
                cmd = None

            now = time.monotonic()
            if cmd == "quit":
                raise QuitSession()
            if cmd == "toggle_pause":
                if pause_start is None:
                    pause_start = now
                else:
                    total_paused_time += now - pause_start
                    pause_start = None
            if cmd == "extend":
                if abort_on_extend:
                    return False
                if extend_sec > 0:
                    seconds += extend_sec
                    snooze_min = extend_sec // 60
                    print(f"\n⏱️  +{snooze_min} min added", flush=True)

            # Derive both the bar and countdown from the same active time.
            effective_now = pause_start if pause_start is not None else now
            elapsed = max(0.0, effective_now - start_time - total_paused_time)
            remaining = max(0, math.ceil(seconds - elapsed))
            description = f"0:{remaining // 60:02d}:{remaining % 60:02d}"
            if pause_start is not None:
                description += " [yellow](PAUSED)[/yellow]"
            prog.update(
                task,
                total=seconds,
                completed=min(seconds, elapsed),
                description=description,
            )
            if pause_start is None and elapsed >= seconds:
                break

    return True


def _drain_queue(q: queue.Queue) -> None:
    """Discard all pending items to prevent stale commands crossing phase boundaries."""
    while True:
        try:
            q.get_nowait()
        except queue.Empty:
            break


def run_cycle(
    work_sec: int,
    break_sec: int,
    playlist: list[str],
    break_sound: str | None,
    control_queue: queue.Queue,
    timer_queue: queue.Queue,
    remaining_work_sec: int | None = None,
    spotify_player=None,
    snooze_sec: int = 0,
) -> None:
    """Single work → break cycle."""
    total_work = remaining_work_sec if remaining_work_sec is not None else work_sec

    # ---- Work Phase ----
    music_stop = threading.Event()
    if spotify_player:
        from pomodoro.spotify_player import spotify_player_loop

        music_thread = threading.Thread(
            target=spotify_player_loop,
            args=(spotify_player, control_queue, music_stop),
            daemon=True,
        )
    else:
        music_thread = threading.Thread(
            target=music_player_loop,
            args=(playlist, control_queue, True, music_stop),
            daemon=True,
        )
    music_thread.start()
    run_phase("Work", total_work, timer_queue, extend_sec=snooze_sec)

    music_stop.set()
    if spotify_player:
        spotify_player.pause()
    else:
        pygame.mixer.music.stop()

    # Drain queues so stale commands don't bleed into the break phase
    _drain_queue(control_queue)
    _drain_queue(timer_queue)

    beep()
    print("\n🛀  Starting break…\n")

    # ---- Break Phase (loops on snooze) ----
    while True:
        if break_sound:
            try:
                with filter_empty_id3_comment_warning():
                    pygame.mixer.music.load(break_sound)
                pygame.mixer.music.play(-1)
            except Exception as exc:  # noqa: BLE001
                print(f"[!] Couldn't play break sound: {exc}")

        completed = run_phase("Break", break_sec, timer_queue, abort_on_extend=snooze_sec > 0)

        pygame.mixer.music.stop()
        _drain_queue(control_queue)
        _drain_queue(timer_queue)

        if completed:
            beep()
            print("\n✅  Break over — back to work!\n")
            break

        # 'a' pressed during break → snooze work session, then back to break
        snooze_min = snooze_sec // 60
        print(f"\n⏱️  Snooze — +{snooze_min} min work…\n")

        snooze_stop = threading.Event()
        if spotify_player:
            from pomodoro.spotify_player import spotify_player_loop
            snooze_thread = threading.Thread(
                target=spotify_player_loop,
                args=(spotify_player, control_queue, snooze_stop),
                daemon=True,
            )
        else:
            snooze_thread = threading.Thread(
                target=music_player_loop,
                args=(playlist, control_queue, True, snooze_stop),
                daemon=True,
            )
        snooze_thread.start()
        run_phase("Work", snooze_sec, timer_queue, extend_sec=snooze_sec)
        snooze_stop.set()
        if spotify_player:
            spotify_player.pause()
        else:
            pygame.mixer.music.stop()
        _drain_queue(control_queue)
        _drain_queue(timer_queue)
        beep()
        print("\n🛀  Back to break…\n")


# --------------------------------------------------------------------------- #
#                                   MAIN                                      #
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="CLI Lo-fi Pomodoro Timer")

    parser.add_argument("--work", type=int, default=25, help="work minutes (25)")
    parser.add_argument("--short", type=int, default=5, help="short break minutes (5)")
    parser.add_argument("--long", type=int, default=15, help="long break minutes (15)")
    parser.add_argument("--cycles", type=int, default=4, help="work/break cycles (4)")
    parser.add_argument("--music-folder", type=str, help="folder with tracks")
    parser.add_argument(
        "--no-work-music", action="store_true", help="disable music during work"
    )
    parser.add_argument(
        "--no-break-sound", action="store_true", help="disable sound in breaks"
    )
    parser.add_argument(
        "--break-sound",
        type=str,
        default="random",
        help="break sound to use (default: random). Can be one of: "
        + ", ".join(BREAK_SOUND_OPTIONS.keys())
        + ", or a path to a custom sound file",
    )
    parser.add_argument(
        "--volume", type=float, default=1.0, help="volume 0.0–1.0 (1.0)"
    )
    parser.add_argument(
        "--resume",
        type=int,
        help="resume with X minutes remaining in the first work cycle",
    )
    parser.add_argument(
        "--reset-ignored",
        action="store_true",
        help="reset the list of ignored songs",
    )
    parser.add_argument(
        "--snooze",
        type=int,
        default=5,
        metavar="N",
        help="snooze duration in minutes when prompted at end of work phase (default: 5; 0 to disable)",
    )
    parser.add_argument(
        "--spotify",
        nargs="?",
        const="",
        default=None,
        metavar="PLAYLIST",
        help="use Spotify; optionally pass a preset or playlist URI (otherwise keep current playback)",
    )
    parser.add_argument(
        "--spotify-playlist",
        type=str,
        help="legacy alias for passing a playlist after --spotify",
    )
    parser.add_argument(
        "--spotify-device",
        type=str,
        help="target Spotify device name (e.g. 'MacBook Pro')",
    )
    parser.add_argument(
        "--spotify-devices",
        action="store_true",
        help="list available Spotify devices and exit",
    )
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()

    if not 0.0 <= args.volume <= 1.0:
        parser.error("Volume must be between 0.0 and 1.0")

    # Handle reset ignored songs
    if args.reset_ignored:
        reset_ignored_songs()
        return

    # Handle --spotify-devices
    if args.spotify_devices:
        from pomodoro.spotify_player import list_devices
        list_devices()
        return

    # Convert resume time to seconds if provided
    remaining_work_sec = args.resume * 60 if args.resume is not None else None
    if remaining_work_sec is not None:
        print(f"\n⏱️  Resuming with {args.resume} minutes remaining in first work cycle")

    # ---------- Spotify mode ----------
    spotify_enabled = args.spotify is not None
    spotify_player = None
    if spotify_enabled:
        from pomodoro.spotify_player import SpotifyPlayer, resolve_playlist

        try:
            if args.spotify and args.spotify_playlist:
                parser.error(
                    "Pass the Spotify playlist either after --spotify or with "
                    "--spotify-playlist, not both"
                )
            playlist_name = args.spotify or args.spotify_playlist
            playlist_uri = resolve_playlist(playlist_name)
            if playlist_name and playlist_uri is None:
                sys.exit(1)

            spotify_player = SpotifyPlayer(
                playlist_uri=playlist_uri,
                device_name=args.spotify_device,
            )
        except RuntimeError as e:
            print(f"[!] {e}")
            sys.exit(1)

        if not spotify_player.authenticate():
            sys.exit(1)

    # ---------- Load audio ----------
    playlist: list[str] = []
    if not spotify_enabled and not args.no_work_music:
        if args.music_folder:
            playlist = load_music_files(args.music_folder)
        else:
            playlist = get_default_playlist()

        if not playlist:
            print("[!] No tracks found – running without work music.")

    break_sound = None if args.no_break_sound else get_break_sound(args.break_sound)
    if not break_sound and not args.no_break_sound:
        print(f"[!] Break sound '{args.break_sound}' not found – muted breaks.")

    pygame.mixer.init()
    pygame.mixer.music.set_volume(args.volume)

    # ---------- Key listener ----------
    control_queue: queue.Queue = queue.Queue()
    timer_queue: queue.Queue = queue.Queue()
    stop_event = threading.Event()
    key_listener = start_key_listener([control_queue, timer_queue], stop_event)
    snooze_hint = f", 'a' to add +{args.snooze} min work" if args.snooze > 0 else ""
    print(
        f"🎹  Press 's' to skip, 'p' to pause/unpause, 'i' to ignore song, 'q' to quit{snooze_hint}\n"
    )

    # ---------- Cycles ----------
    def _cleanup():
        stop_event.set()
        key_listener.join(timeout=0.5)
        if spotify_player:
            spotify_player.pause()
        pygame.mixer.music.stop()
        pygame.mixer.quit()

    try:
        for cycle in range(1, args.cycles + 1):
            print(f"\n🔄  Cycle {cycle} of {args.cycles}")
            # Only use remaining time for the first cycle
            remaining = remaining_work_sec if cycle == 1 else None
            run_cycle(
                args.work * 60,
                args.short * 60,
                playlist,
                break_sound,
                control_queue,
                timer_queue,
                remaining,
                spotify_player=spotify_player,
                snooze_sec=args.snooze * 60,
            )

        # ---------- Long break ----------
        print(f"\n🎉  {args.cycles} cycles done — enjoy a longer break!")
        run_phase("Long Break", args.long * 60, timer_queue, abort_on_extend=args.snooze > 0)
        beep()
        print("\n🏁  All done! Great job.")
    except (QuitSession, KeyboardInterrupt):
        print("\n\n👋  Session ended.")
    finally:
        _cleanup()


if __name__ == "__main__":
    main()
