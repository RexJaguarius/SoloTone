"""Quit asks about unsaved changes; the last profile comes back on startup."""
import json, pathlib, sys, tempfile
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import solotone as st

_tmp = pathlib.Path(tempfile.mkdtemp())
st.SESSION_FILE = _tmp / "s.json"
st.MIDI_MAP_FILE = _tmp / "m.json"
st.ERROR_LOG = _tmp / "e.log"
st.CRASH_LOG = _tmp / "c.log"

APP = st.App()
APP.update()
ASKED = []


def answer(v):
    st.messagebox.askyesnocancel = lambda *a, **k: (ASKED.append(a), v)[1]


def test_clean_rig_quits_without_asking():
    APP._mark_profile_clean()
    answer(True)
    assert APP._confirm_unsaved() and not ASKED


def test_changes_prompt_and_choices():
    path = str(_tmp / "p.stprofile")
    assert APP._save_profile_to(path)
    assert not APP._profile_dirty()
    APP._set_pedal_on("reverb", True)
    assert APP._profile_dirty()
    answer(None)
    assert not APP._confirm_unsaved() and len(ASKED) == 1          # Cancel: stay
    answer(False)
    assert APP._confirm_unsaved() and APP._profile_dirty()          # No: quit, file untouched
    assert json.load(open(path))["pedals"]["reverb_on"] is False
    answer(True)
    assert APP._confirm_unsaved() and not APP._profile_dirty()      # Yes: saved
    assert json.load(open(path))["pedals"]["reverb_on"] is True


def test_last_profile_is_restored_when_present():
    path = APP._current_profile_path
    APP._save_session()
    APP._set_pedal_on("reverb", False)
    APP._pending_session = json.load(open(st.SESSION_FILE))
    assert APP._pending_session["profile_path"] == path
    APP._restore_file_paths()
    assert APP._current_profile_path == path and APP.amp.pedals.reverb_on
    pathlib.Path(path).unlink()
    APP._set_pedal_on("reverb", False)
    APP._restore_file_paths()                                       # file gone: no crash, rig left alone
    assert not APP.amp.pedals.reverb_on


def test_status_bar_title_and_recent():
    APP._mark_profile_clean()
    APP.say("hello there", "ok")
    assert APP.status_lbl.cget("text") == "hello there" and APP._status_hist[-1][2] == "hello there"
    path = str(_tmp / "q.stprofile")
    assert APP._save_profile_to(path)
    APP._update_title()
    assert APP.title().startswith("q  -  SoloTone") and not APP.title().startswith("*")
    assert APP._recent_profiles[0] == path
    APP._set_pedal_on("chorus", True)
    APP._update_title()
    assert APP.title().startswith("* q")
    APP._status_until = 0
    APP._status_tick()
    assert "Amp stopped" in APP.status_lbl.cget("text")
    APP._set_pedal_on("chorus", False)


def test_load_can_be_undone():
    a = str(_tmp / "a.stprofile"); b = str(_tmp / "b.stprofile")
    APP._set_pedal_on("reverb", True); APP._save_profile_to(a)
    APP._set_pedal_on("reverb", False); APP._save_profile_to(b)
    APP._load_profile_path(a)
    assert APP.amp.pedals.reverb_on and APP._status_action and APP._status_action[0] == "Undo"
    APP._status_run_action()
    assert not APP.amp.pedals.reverb_on and APP._current_profile_path == b


if __name__ == "__main__":
    for n, f in list(globals().items()):
        if n.startswith("test_") and callable(f):
            f(); print("PASS", n)
    APP.destroy()
