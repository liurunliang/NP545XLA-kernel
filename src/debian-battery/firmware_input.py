"""Opt-in adoption of the observed 15 V input; no PD or input-setting writes."""
from charge_startup import check_idle_pack, full_idle, wait_full
from hotplug import FIRMWARE_CHARGE, StopCharge, charge_after_replug, profile
from keepcharge import log, pack, pack_target, stopping

INPUT_MV = 15000
INPUT_RAW = 0x2e00  # Both IIN_HOST and IIN_DPM in the 2026-11-16 capture.
CHARGE_MV = 8760
MODE = "firmware-15v-v1"


class PreservedInput:
    """Narrow view of the existing charger; only charge-current writes are exposed."""
    def __init__(self, chip):
        self.chip = chip

    def word(self, reg):
        return self.chip.word(reg)

    def input_present(self):
        return self.chip.input_present()

    def settings(self, expected, *, voltage=CHARGE_MV):
        if voltage != CHARGE_MV:
            raise StopCharge("unreviewed firmware battery voltage limit")
        self.chip.settings(expected, voltage=voltage)

    def check_limits(self):
        if (self.word(0x3f), self.word(0x22)) != (INPUT_RAW, INPUT_RAW):
            raise StopCharge("firmware input limits changed or are unreviewed")

    def set_current(self, ma):
        return self.chip.set_current(ma)

    def limit_input(self, **unused):
        raise StopCharge("firmware input initialization is forbidden")


def adopt_input(events, sink, chip, pd):
    """Reuse a live 15 V / 3 A contract and the exact observed input configuration.

    The normal 12 V policy remains separate. This path never selects a PDO,
    enables a consumer switch, restores a pack voltage or rewrites input limits.
    A missing path or unknown preset is rejected, even if the pack is full.
    """
    if (pd.get("stable_state") is not True or pd.get("attached") is not True
            or pd.get("source") is not False or pd.get("pd_state") != 21
            or (pd.get("requested_mV"), pd.get("requested_mA")) != (INPUT_MV, 3000)):
        raise StopCharge("firmware contract is not already stable at 15 V / 3 A")
    known = profile(pd, INPUT_MV)
    if pd.get("selected_pdo") != known[0]:
        raise StopCharge("firmware selected PDO does not match the live contract")
    sink.check(known, INPUT_MV)
    preserved = PreservedInput(chip)
    current = chip.word(0x14)
    if current not in (0, FIRMWARE_CHARGE[CHARGE_MV]):
        raise StopCharge("unreviewed firmware initial charge target")
    preserved.settings(current)
    preserved.check_limits()
    if not preserved.input_present() or not sink.switches():
        raise StopCharge("firmware input path is not already enabled")
    battery = pack()
    full = full_idle(battery)
    if full:
        check_idle_pack(battery)
        if current:
            raise StopCharge("full pack has a nonzero charge target")
    else:
        pack_target(battery, starting=current == 0)
    # Repeat the stable contract/settings checks immediately before adoption.
    sink.check(known, INPUT_MV)
    preserved.settings(current)
    preserved.check_limits()
    proof = dict(input_mode=MODE, input_mV=INPUT_MV, input_limit_raw=INPUT_RAW,
                 input_pdo_index=known[0], input_pdo=known[1])
    if stopping.is_set():
        return
    log("firmware-input-ready", **proof, charge_voltage_mV=CHARGE_MV,
        previous_mA=current, **battery)
    def on_full():
        return wait_full(events, sink, preserved, known, input_voltage=INPUT_MV,
                         charge_voltage=CHARGE_MV, input_proof=proof)
    if full and not on_full():
        return
    charge_after_replug(sink, preserved, known, wait=events.wait_charging,
                       initial_current=current, voltage=CHARGE_MV, on_full=on_full,
                       input_voltage=INPUT_MV, preserve_input=True, input_proof=proof)
