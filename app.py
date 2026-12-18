"""Browser UI glue running in PyScript (MicroPython)."""

import sys

from pyscript import document, when

import core

count = 0


def init() -> None:
    status = document.querySelector("#runtime-status")
    status.removeAttribute("aria-busy")
    status.textContent = "MicroPython ready"

    info = document.querySelector("#runtime-info")
    info.textContent = f"Runtime: {sys.version}"

    document.querySelector("#greet-btn").disabled = False
    document.querySelector("#counter-btn").disabled = False
    document.querySelector("#greeting-output").textContent = core.greet("")


@when("submit", "#greet-form")
def on_greet(event) -> None:
    event.preventDefault()
    name_input = document.querySelector("#name-input")
    output = document.querySelector("#greeting-output")
    output.textContent = core.greet(name_input.value)


@when("click", "#counter-btn")
def on_counter_click(event) -> None:
    global count
    count = core.next_count(count)
    label = "time" if count == 1 else "times"
    document.querySelector("#counter-btn").textContent = f"Clicked {count} {label}"


init()
