"""Texts and percentages of the two SD-mode bars (no Qt): Prepare (the next files) and Install (the current one)."""
from .utility_functions import format_size

PREPARE_COLOR = '#00ACC1'     # cyan: readable on the light and on the dark theme
INSTALL_COLOR = '#43A047'     # green
BAR_STYLE = 'QProgressBar::chunk {{ background-color: {}; }}'


def prepare_view(ahead: dict):
    """(label, percent) of the Prepare bar from job.ahead = {count, bytes, name, percent}."""
    count, size, name, pct = ahead.get('count', 0), ahead.get('bytes', 0), ahead.get('name', ''), ahead.get('percent', 0)
    ready = f'{count} ready ({format_size(size)})' if count else ''
    if name:
        return f'Prepare: {name}  {pct}%' + (f'  ·  {ready}' if ready else ''), max(0, min(100, pct))
    if count:
        return f'Prepare: {ready}', 100
    return 'Prepare: idle', 0          # nothing is ahead: the last file is writing, or the queue is done


def install_view(file: str, done: int, size: int, speed: float):
    """(label, percent) of the Install bar: the file that is written now."""
    pct = max(0, min(100, 100 * done // size)) if size > 0 else 0
    if not file:
        return 'Install: idle', 0
    text = f'Install: {file}  {pct}%'
    if speed > 0:
        text += f'  {speed / (1 << 20):.1f} MB/s'
    return text, pct


def speed_text(write: float, effective: float) -> str:
    """The speed line: what the writer does now, and what the person gets (bytes per second in)."""
    return f'Write: {write / (1 << 20):.1f} MB/s   Effective: {effective / (1 << 20):.1f} MB/s'


def pause_button(requested: bool, held: bool, stopping: bool, file: str = ''):
    """(label, enabled, tooltip) of the Pause / Resume button next to Stop."""
    if stopping:
        return 'Pause', False, 'The queue is stopping'
    if held:
        return 'Paused', True, 'Resume: write the next prepared file now'
    if requested:
        return 'Pausing…', True, f'{file or "The current file"} is finished first. Press to resume: do not pause after it'
    return 'Pause', True, 'Finish the file that is written now, then wait before the next one'
