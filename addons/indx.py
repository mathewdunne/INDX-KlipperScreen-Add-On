# INDX KlipperScreen add-on: live INDX state for panels/indx.py
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# KlipperScreen subscribes to a fixed object list. The INDX state lives in
# save_variables and gcode_macro TOOL_POSITIONS, so add them to that
# subscription. The initial values already arrive with KlipperScreen's
# query of every object at connect; only the updates were missing.
#
# Also opens the spool (or colour) picker when a load finishes:
# _LOAD_FILAMENT_FEED ends with "action:indx_loaded <tool>". KlipperScreen
# never passes action lines to panels, and ks_show does nothing when the
# panel is already on screen, so the action is caught here.
#
# Also mirrors each tool's filament into Moonraker's lane_data database,
# which OrcaSlicer's filament sync reads. Same keys and fields as Mainsail
# (T<n>: lane, material, color, bed_temp, nozzle_temp), but Mainsail only
# writes it from its own Change Spool dialog, so spools set here, by macro,
# or by hand (no Spoolman) never reached it.

import logging

OBJECTS = {
    "save_variables": ["variables"],
    "gcode_macro TOOL_POSITIONS": ["tool_count"],
}
MAX_TOOLS = 8


class LaneSync:
    def __init__(self, screen):
        self.screen = screen
        self.reset()

    def reset(self):
        self.spools = {}
        self.fetched = set()  # spool ids self.spools was loaded for
        self.loading = False
        self.written = {}

    def update(self):
        printer = self.screen.printer
        svv = printer.get_stat("save_variables", "variables") or {}
        count = printer.get_stat("gcode_macro TOOL_POSITIONS", "tool_count")
        count = max(0, min(int(count or 0), MAX_TOOLS))
        ids = {svv.get(f"t{n}__spool_id") for n in range(count)} - {None}
        if self.loading:
            return
        if printer.spoolman and ids != self.fetched:
            # Reassigning refreshes the cache, so a new spool's data is current
            self.fetched = ids
            self.loading = True
            self.screen.spoolman_api.load_all_spools(allow_archived=True, callback=self._got_spools)
            return
        for n in range(count):
            self._write(f"T{n}", self._lane(n, svv))

    def _got_spools(self, spools):
        self.loading = False
        if isinstance(spools, list):
            self.spools = {s["id"]: s for s in spools if "id" in s}
        else:
            logging.warning("INDX: could not load spools for lane_data")
        self.update()

    def _lane(self, n, svv):
        spool = self.spools.get(svv.get(f"t{n}__spool_id")) or {}
        fil = spool.get("filament") or {}
        color = fil.get("color_hex") or (fil.get("multi_color_hexes") or "").split(",")[0]
        lane = {
            "lane": str(n),  # Orca skips a lane that is not a string
            "color": color or svv.get(f"t{n}_fil_color") or "",
            "material": fil.get("material") or svv.get(f"t{n}_fil_type") or "",
        }
        if fil.get("settings_bed_temp"):
            lane["bed_temp"] = fil["settings_bed_temp"]
        if fil.get("settings_extruder_temp"):
            lane["nozzle_temp"] = fil["settings_extruder_temp"]
        return lane

    def _write(self, key, value):
        if self.written.get(key) == value:
            return
        self.written[key] = value
        params = {"namespace": "lane_data", "key": key, "value": value}
        self.screen._ws.send_method("server.database.post_item", params, self._posted, key)

    def _posted(self, response, method, params, key):
        if "error" in response:
            logging.warning(f"INDX: lane_data {key} not written: {response['error']}")
            self.written.pop(key, None)  # retried on the next update


def init(screen):
    lanes = LaneSync(screen)
    original = screen.ws_subscribe

    def ws_subscribe():
        api = screen._ws.api
        subscribe = api.object_subscription

        def object_subscription(updates):
            updates.setdefault("objects", {}).update(OBJECTS)
            return subscribe(updates)

        # Only for the duration of this call, so nothing else sees the patch
        api.object_subscription = object_subscription
        try:
            result = original()
        finally:
            del api.object_subscription
        # Every (re)connect rewrites all lanes once
        lanes.reset()
        lanes.update()
        return result

    screen.ws_subscribe = ws_subscribe
    logging.info("INDX: save_variables added to the subscription")

    process_update = screen.process_update

    def indx_process_update(action, data, *args):
        process_update(action, data, *args)
        if action == "notify_status_update" and (
            "save_variables" in data or "gcode_macro TOOL_POSITIONS" in data
        ):
            lanes.update()

    screen.process_update = indx_process_update

    process_action = screen.process_action

    def indx_process_action(action):
        if not action.startswith("indx_loaded"):
            return process_action(action)
        try:
            tool = int(action.split()[1])
        except (IndexError, ValueError):
            logging.warning(f"INDX: bad action {action!r}")
            return
        if screen._cur_panels and screen._cur_panels[-1] == "indx":
            screen.panels["indx"].pick_filament(tool)
        else:
            screen.show_panel("indx", extra=tool)

    screen.process_action = indx_process_action
