"""The chosen mic is still found after Windows renames it on reconnection."""

import main


def test_same_interface_after_reconnection():
    saved = "Input (6- SSL 2+ MKII USB Audio"
    assert main.same_mic("Input (3- SSL 2+ MKII USB Audio", saved)
    assert main.same_mic("Input (SSL 2+ MKII USB Audio De", saved)


def test_other_devices_do_not_match():
    saved = "Input (6- SSL 2+ MKII USB Audio"
    assert not main.same_mic("Microphone (HyperX Cloud III S", saved)
    assert not main.same_mic("Loopback L/R (3- SSL 2+ MKII US", saved)
