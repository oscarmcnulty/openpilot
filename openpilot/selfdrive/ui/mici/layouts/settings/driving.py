from openpilot.cereal import log

from openpilot.system.ui.widgets.scroller import NavScroller
from openpilot.selfdrive.ui.mici.widgets.button import BigParamControl, BigMultiParamToggle, BigMultiToggle
from openpilot.system.ui.lib.application import gui_app
from openpilot.selfdrive.ui.layouts.settings.common import restart_needed_callback
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.selfdrive.ui.mici.layouts.settings.initial_cruise_speed import InitialCruiseSpeedButton

PERSONALITY_TO_INT = log.LongitudinalPersonality.schema.enumerants

TIMEOUT_OPTIONS = ["no sleep", "2s", "3s", "5s", "10s"]
TIMEOUT_VALUES = [0, 2, 3, 5, 10]

BRIGHTNESS_OPTIONS = ["auto", "0.1%", "0.5%", "1%"]
BRIGHTNESS_VALUES = [0, 1, 5, 10]


class DrivingLayoutMici(NavScroller):
  def __init__(self):
    super().__init__()

    self._personality_toggle = BigMultiParamToggle("driving personality", "LongitudinalPersonality", ["aggressive", "standard", "relaxed"],
                                                   description="Standard is recommended.\n" +
                                                               "Aggressive follows closer, with firmer gas and braking.\n" +
                                                               "Relaxed follows at the same distance as Standard, with gentler acceleration.\n" +
                                                               "Use the steering wheel distance button on supported cars.")
    self._initial_cruise_speed = InitialCruiseSpeedButton()
    self._initial_cruise_speed.set_visible(lambda: ui_state.CP is not None and ui_state.has_longitudinal_control and not ui_state.CP.pcmCruise)
    ldw_toggle = BigParamControl("lane departure warnings", "IsLdwEnabled",
                                 description="Warn when you drift across a detected lane line.\n" +
                                             "Only above 31 mph (50 km/h), with no turn signal.")
    always_on_dm_toggle = BigParamControl("always-on driver monitor", "AlwaysOnDM", description="Monitor the driver even when openpilot is not engaged.")
    enable_openpilot = BigParamControl("enable openpilot", "OpenpilotEnabledToggle", toggle_callback=restart_needed_callback,
                                       description="Enable to use openpilot driver assistance.\n" +
                                                   "Disable to use your car's stock driver assistance.")

    # Volvo-specific toggles
    volvo_double_tap = BigParamControl("double-tap cruise engage", "VolvoDoubleTapCruise", toggle_callback=restart_needed_callback)
    volvo_spoof_pa = BigParamControl("PA: spoof hands on wheel", "VolvoSpoofPAHandsOnWheel", toggle_callback=restart_needed_callback)

    # Screen settings
    current_timeout = ui_state.params.get("OnroadScreenSleepTimeout", return_default=True) or 0
    try:
      timeout_idx = TIMEOUT_VALUES.index(current_timeout)
    except (ValueError, TypeError):
      timeout_idx = 0
    self._screen_sleep_toggle = BigMultiToggle("screen sleep", TIMEOUT_OPTIONS, select_callback=self._set_screen_sleep)
    self._screen_sleep_toggle.set_value(TIMEOUT_OPTIONS[timeout_idx])

    current_brightness = ui_state.params.get("OnroadBrightnessPercent", return_default=True) or 0
    try:
      brightness_idx = BRIGHTNESS_VALUES.index(current_brightness)
    except (ValueError, TypeError):
      brightness_idx = 0
    self._brightness_toggle = BigMultiToggle("brightness", BRIGHTNESS_OPTIONS, select_callback=self._set_brightness)
    self._brightness_toggle.set_value(BRIGHTNESS_OPTIONS[brightness_idx])

    self._scroller.add_widgets([
      self._personality_toggle,
      self._initial_cruise_speed,
      always_on_dm_toggle,
      ldw_toggle,
      volvo_double_tap,
      volvo_spoof_pa,
      self._screen_sleep_toggle,
      self._brightness_toggle,
      enable_openpilot,
    ])

    # Toggle lists
    self._refresh_toggles = (
      ("IsLdwEnabled", ldw_toggle),
      ("AlwaysOnDM", always_on_dm_toggle),
      ("OpenpilotEnabledToggle", enable_openpilot),
      ("VolvoDoubleTapCruise", volvo_double_tap),
      ("VolvoSpoofPAHandsOnWheel", volvo_spoof_pa),
    )

    enable_openpilot.set_enabled(lambda: not ui_state.engaged)
    always_on_dm_toggle.set_enabled(not ui_state.params.get_bool("AlwaysOnDMLock"))
    volvo_double_tap.set_enabled(lambda: not ui_state.engaged)
    volvo_spoof_pa.set_enabled(lambda: not ui_state.engaged)

    if ui_state.params.get_bool("ShowDebugInfo"):
      gui_app.set_show_touches(True)
      gui_app.set_show_fps(True)

    ui_state.add_engaged_transition_callback(self._update_toggles)

  def _set_screen_sleep(self, value: str):
    idx = TIMEOUT_OPTIONS.index(value)
    ui_state.params.put("OnroadScreenSleepTimeout", TIMEOUT_VALUES[idx])

  def _set_brightness(self, value: str):
    idx = BRIGHTNESS_OPTIONS.index(value)
    ui_state.params.put("OnroadBrightnessPercent", BRIGHTNESS_VALUES[idx])

  def _update_state(self):
    super()._update_state()

    if ui_state.sm.updated["selfdriveState"]:
      personality = PERSONALITY_TO_INT[ui_state.sm["selfdriveState"].personality]
      if personality != ui_state.personality and ui_state.started:
        self._personality_toggle.set_value(self._personality_toggle._options[personality])
      ui_state.personality = personality

  def show_event(self):
    super().show_event()
    self._update_toggles()

  def _update_toggles(self):
    ui_state.update_params()
    self._initial_cruise_speed.refresh()

    if ui_state.CP is not None:
      self._personality_toggle.set_visible(ui_state.has_longitudinal_control)

    # Refresh toggles from params to mirror external changes
    for key, item in self._refresh_toggles:
      item.set_checked(ui_state.params.get_bool(key))
