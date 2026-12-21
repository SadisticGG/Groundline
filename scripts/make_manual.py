"""Writes demo/knowledge/voltra-x200-manual.pdf. Run: uv run scripts/make_manual.py"""

from datetime import UTC, datetime
from pathlib import Path

from fpdf import FPDF

PAGES = [
    (
        "Getting started",
        [
            "Charge the headphones fully before first use. A full charge takes 2 hours over USB-C "
            "and lasts up to 38 hours, or 26 hours with noise cancelling on.",
            "A 10-minute charge gives about 4 hours of playback.",
            "The light is orange while charging and turns off when the battery is full.",
        ],
    ),
    (
        "Pairing",
        [
            "Hold the power button for 5 seconds until the light blinks blue. Choose Voltra X200 "
            "in the Bluetooth settings of your phone.",
            "The headphones remember 8 devices and can stay connected to 2 of them at once.",
            "To reset the headphones, hold the power and volume-down buttons together for "
            "10 seconds. The light blinks white three times and all paired devices are forgotten.",
        ],
    ),
    (
        "Care and troubleshooting",
        [
            "The headphones are splash resistant (IPX4). Do not use them in the shower or a pool.",
            "Wipe the ear cushions with a dry cloth. Replacement cushions have the part number "
            "VX200-EC and should be changed about once a year.",
            "If there is no sound on one side, clean the contacts under the ear cushion and reset "
            "the headphones. If that does not help, contact support about the warranty.",
        ],
    ),
]


def main() -> None:
    doc = FPDF()
    doc.set_title("Voltra X200 headphones: user manual")
    doc.set_creation_date(datetime(2026, 1, 1, tzinfo=UTC))  # the same bytes every time
    for heading, paragraphs in PAGES:
        doc.add_page()
        doc.set_font("helvetica", "B", 16)
        doc.cell(0, 12, heading, new_x="LMARGIN", new_y="NEXT")
        doc.set_font("helvetica", size=11)
        for text in paragraphs:
            doc.multi_cell(0, 6, text, new_x="LMARGIN", new_y="NEXT")
            doc.ln(3)
    doc.output(str(Path(__file__).parents[1] / "demo/knowledge/voltra-x200-manual.pdf"))


if __name__ == "__main__":
    main()
