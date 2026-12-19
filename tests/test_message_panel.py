"""The panel drawn in place of one with nothing to show (system_screens.message_panel)."""

from PIL import Image

from countdown_renderer.system_screens import message_panel
from countdown_renderer.system_screens.message_panel import MessagePanel


def test_a_logo_is_read_from_disk_once_and_left_closed(monkeypatch):
    message_panel.logo_image.cache_clear()
    opened: list[Image.Image] = []
    real_open = Image.open

    def counting_open(*args, **kwargs):
        image = real_open(*args, **kwargs)
        opened.append(image)
        return image

    monkeypatch.setattr(Image, "open", counting_open)
    panel = MessagePanel("Spotify", "Not available", "spotify_logo.png")

    first = panel.render(200, 100)
    second = panel.render(200, 100)

    assert len(opened) == 1
    assert opened[0].fp is None  # closed
    assert first.tobytes() == second.tobytes()
