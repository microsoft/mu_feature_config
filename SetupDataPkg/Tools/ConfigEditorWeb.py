## @ ConfigEditorWeb.py
#
# Web-based drop-in UI for MU Feature Config (SetupDataPkg\Tools).
# Uses only Python standard library (http.server) and delegates all XML/VL/SVD/CSV
# and UEFI Variable operations to the existing mu_feature_config Tools modules.
#
# SPDX-License-Identifier: BSD-2-Clause-Patent
##

import argparse
import base64
import ctypes
import datetime
import json
import os
import secrets
import sys
import tempfile
import threading
import types
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.dont_write_bytecode = True

TOKEN_HEADER = "X-Config-Editor-Token"
TOKEN_PLACEHOLDER = "__CONFIG_EDITOR_TOKEN__"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "::1")
WILDCARD_HOSTS = ("", "0.0.0.0", "::")


def _check_admin_mode():
    """Return True if the current process runs with Administrator/root privileges."""
    if os.name == "nt":
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    if os.name == "posix":
        return os.getuid() == 0
    return False


def _install_uefi_stubs_if_needed():
    """Install lightweight stubs when edk2toollib is unavailable so offline editing still works."""
    try:
        import edk2toollib.os.uefivariablesupport  # noqa: F401
        return True
    except ImportError:
        pass

    write_stub = types.ModuleType("WriteConfVarListToUefiVars")

    def _missing_write(*args, **kwargs):
        """Raise an explicit error when UEFI write is attempted without edk2toollib."""
        raise RuntimeError("edk2toollib is not installed; live UEFI variable write is unavailable.")

    write_stub.set_variable_from_file = _missing_write
    write_stub.delete_var_by_guid_name = _missing_write
    sys.modules["WriteConfVarListToUefiVars"] = write_stub

    read_stub = types.ModuleType("ReadUefiVarsToConfVarList")

    def _missing_read(*args, **kwargs):
        """Raise an explicit error when UEFI read is attempted without edk2toollib."""
        raise RuntimeError("edk2toollib is not installed; live UEFI variable read is unavailable.")

    read_stub.read_all_uefi_vars = _missing_read
    sys.modules["ReadUefiVarsToConfVarList"] = read_stub

    board_stub = types.ModuleType("BoardMiscInfo")

    def _stub_none(*args, **kwargs):
        """Return None when BoardMiscInfo cannot query firmware without edk2toollib."""
        return None

    def _stub_mfci():
        """Return Offline status for MFCI policy when edk2toollib is unavailable."""
        return "Offline (no edk2toollib)"

    board_stub.locate_smbios_entry = _stub_none
    board_stub.get_schema_xml_hash_from_bios = _stub_none
    board_stub.get_mfci_policy = _stub_mfci
    sys.modules["BoardMiscInfo"] = board_stub
    return False


def _install_xmlschema_stub_if_needed():
    """Install a no-op xmlschema stub when xmlschema is not installed so XML loading still works."""
    try:
        import xmlschema  # noqa: F401
        return True
    except ImportError:
        pass

    xmlschema_stub = types.ModuleType("xmlschema")

    class _NoOpXMLSchema:
        """Fallback XMLSchema validator when the xmlschema package is absent."""

        def __init__(self, xsd_path):
            """Store xsd_path without performing XSD validation."""
            self.xsd_path = xsd_path

        def validate(self, xml_path):
            """Skip XSD validation when xmlschema is not installed."""
            return None

    xmlschema_stub.XMLSchema = _NoOpXMLSchema
    sys.modules["xmlschema"] = xmlschema_stub
    return False


def _extract_numeric_bounds(fmt):
    """Extract optional (min_val, max_val) from a VariableList format object."""
    min_val = getattr(fmt, "min", None)
    max_val = getattr(fmt, "max", None)
    return min_val, max_val


def _build_svd_xml(settings_list, version=1, lsv=1):
    """Build a compact SettingsPacket SVD XML string matching ConfigEditor.py format."""
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
    parts = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<SettingsPacket xmlns="urn:UefiSettings-Schema">',
        "<CreatedBy>Dfci Testcase Libraries</CreatedBy>",
        f"<CreatedOn>{timestamp}</CreatedOn>",
        f"<Version>{version}</Version>",
        f"<LowestSupportedVersion>{lsv}</LowestSupportedVersion>",
        "<Settings>",
    ]
    for setting_id, b64_val in settings_list:
        parts.append("<Setting>")
        parts.append(f"<Id>{setting_id}</Id>")
        parts.append(f"<Value>{b64_val}</Value>")
        parts.append("</Setting>")
    parts.append("</Settings>")
    parts.append("</SettingsPacket>")
    return "".join(parts)


class ConfigSession:
    """Stateful session wrapping one or more CGenNCCfgData instances."""

    def __init__(self, tools_dir):
        """Initialize the session and bind to mu_feature_config Tools modules."""
        self.lock = threading.Lock()
        self.tools_dir = Path(tools_dir).resolve()
        if str(self.tools_dir) not in sys.path:
            sys.path.insert(0, str(self.tools_dir))

        self.runtime_uefi_available = _install_uefi_stubs_if_needed()
        self.xmlschema_available = _install_xmlschema_stub_if_needed()
        self.admin_mode = _check_admin_mode()

        import GenNCCfgData
        import CommonUtility
        import BoardMiscInfo
        import WriteConfVarListToUefiVars
        import ReadUefiVarsToConfVarList
        from VariableList import Schema, write_csv

        self._gen_mod = GenNCCfgData
        self._common_mod = CommonUtility
        self._board_mod = BoardMiscInfo
        self._uefi_write = WriteConfVarListToUefiVars
        self._uefi_read = ReadUefiVarsToConfVarList
        self._schema_cls = Schema
        self._write_csv = write_csv

        self.cfg_entries = []
        self.temp_files = []
        self.system_info = self._collect_system_info()

    def _collect_system_info(self):
        """Query SMBIOS Manufacturing mode, MFCI policy, and BIOS schema XML hash."""
        manufacturing_enabled = 0
        bios_info = self._board_mod.locate_smbios_entry(0)
        if bios_info is not None and len(bios_info) > 0 and len(bios_info[0]) > 0x13:
            char_ext2 = bios_info[0][0x13]
            manufacturing_enabled = (char_ext2 & (0x1 << 6)) >> 6

        bios_hash = self._board_mod.get_schema_xml_hash_from_bios()
        mfci_policy = self._board_mod.get_mfci_policy()

        return {
            "admin_mode": self.admin_mode,
            "runtime_uefi_available": self.runtime_uefi_available,
            "manufacturing_mode": manufacturing_enabled,
            "mfci_policy": str(mfci_policy),
            "bios_schema_xml_hash": bios_hash,
            "tools_dir": str(self.tools_dir),
        }

    def load_xml_path(self, xml_path, clear=False, display_name=None):
        """Load a MU Config schema XML from disk into the session."""
        path_obj = Path(xml_path).resolve()
        if not path_obj.is_file():
            raise FileNotFoundError(f"XML file not found: {path_obj}")

        cfg_obj = self._gen_mod.CGenNCCfgData(str(path_obj))
        org_bin = cfg_obj.generate_binary_array(False)
        xml_hash = self._common_mod.get_xml_full_hash(str(path_obj))

        defaults_by_path = {}
        for item in cfg_obj.knob_shim:
            subknob = item["inst"]
            if subknob.leaf:
                defaults_by_path[item["path"]] = item["value"]

        bios_hash = self.system_info.get("bios_schema_xml_hash")
        hash_mismatch = bios_hash is not None and xml_hash != bios_hash

        entry = {
            "file_id": 0,
            "path": str(path_obj),
            "name": display_name or path_obj.name,
            "cfg_obj": cfg_obj,
            "org_bin": org_bin,
            "xml_hash": xml_hash,
            "hash_mismatch": hash_mismatch,
            "defaults": defaults_by_path,
        }

        with self.lock:
            if clear:
                self.cfg_entries = []
            entry["file_id"] = len(self.cfg_entries)
            self.cfg_entries.append(entry)

        return entry["name"]

    def load_xml_content(self, filename, content_text, clear=False):
        """Write uploaded XML text to a temporary file and load it via CGenNCCfgData."""
        tmp = tempfile.NamedTemporaryFile(
            mode="w",
            suffix=".xml",
            prefix="mu_cfg_",
            encoding="utf-8",
            delete=False,
        )
        tmp.write(content_text)
        tmp.close()
        self.temp_files.append(tmp.name)
        return self.load_xml_path(tmp.name, clear=clear, display_name=filename)

    def get_state_payload(self):
        """Serialize all loaded XML metadata and leaf knobs for the Web UI."""
        with self.lock:
            files_info = []
            knobs_payload = []

            for entry in self.cfg_entries:
                cfg_obj = entry["cfg_obj"]
                files_info.append(
                    {
                        "file_id": entry["file_id"],
                        "name": entry["name"],
                        "path": entry["path"],
                        "xml_hash": entry["xml_hash"],
                        "hash_mismatch": entry["hash_mismatch"],
                    }
                )

                for item in cfg_obj.knob_shim:
                    subknob = item["inst"]
                    if not subknob.leaf:
                        continue

                    itype = item["type"].upper()
                    options = None
                    if itype in ("ENUM_KNOB", "BOOL_KNOB"):
                        options = cfg_obj.get_cfg_item_options(item)

                    min_val, max_val = _extract_numeric_bounds(subknob.format)
                    knob_obj = subknob.knob
                    group_title = knob_obj.pretty_name if knob_obj.pretty_name else knob_obj.name
                    namespace = knob_obj.namespace
                    full_path = item["path"]
                    default_val = entry["defaults"].get(full_path, item["value"])

                    knobs_payload.append(
                        {
                            "id": f"{entry['file_id']}::{full_path}",
                            "file_id": entry["file_id"],
                            "file_name": entry["name"],
                            "namespace": namespace,
                            "group": knob_obj.name,
                            "group_title": group_title,
                            "group_key": f"{entry['file_id']}::{namespace}::{knob_obj.name}",
                            "name": item["name"],
                            "cname": item["cname"],
                            "path": full_path,
                            "type": itype,
                            "value": item["value"],
                            "default_value": default_val,
                            "options": options,
                            "min": min_val,
                            "max": max_val,
                            "size_bytes": subknob.format.size_in_bytes(),
                            "help": item["help"] or "",
                        }
                    )

            return {
                "system": self.system_info,
                "files": files_info,
                "knobs": knobs_payload,
            }

    def update_knob(self, file_id, path, new_value_str):
        """Validate and update a single leaf knob using CGenNCCfgData."""
        with self.lock:
            entry = self._get_entry(file_id)
            cfg_obj = entry["cfg_obj"]
            item = cfg_obj.get_item_by_path(path)
            if item is None:
                raise KeyError(f"Knob not found: {path}")

            subknob = item["inst"]
            old_obj = subknob.value
            try:
                formatted = cfg_obj.set_item_value(str(new_value_str), item)
            except Exception as exc:
                subknob.value = old_obj
                raise ValueError(f"Invalid value '{new_value_str}': {exc}") from exc

            item["value"] = formatted
            default_val = entry["defaults"].get(path, formatted)
            return {
                "path": path,
                "value": formatted,
                "default_value": default_val,
                "modified": formatted != default_val,
            }

    def reset_knob(self, file_id, path):
        """Reset a single leaf knob back to its XML default value."""
        with self.lock:
            entry = self._get_entry(file_id)
            default_val = entry["defaults"].get(path)
            if default_val is None:
                raise KeyError(f"Default value not found for: {path}")
            cfg_obj = entry["cfg_obj"]
            item = cfg_obj.get_item_by_path(path)
            if item is None:
                raise KeyError(f"Knob not found: {path}")
            formatted = cfg_obj.set_item_value(default_val, item)
            item["value"] = formatted
            return {"path": path, "value": formatted}

    def reset_all(self):
        """Reset all knobs across all loaded XML files to their defaults."""
        with self.lock:
            count = 0
            for entry in self.cfg_entries:
                cfg_obj = entry["cfg_obj"]
                for item in cfg_obj.knob_shim:
                    if not item["inst"].leaf:
                        continue
                    default_val = entry["defaults"].get(item["path"])
                    if default_val is not None and item["value"] != default_val:
                        formatted = cfg_obj.set_item_value(default_val, item)
                        item["value"] = formatted
                        count += 1
            return count

    def _restore_equivalent_defaults(self, entry):
        """Restore defaults whose text changed only from binary rounding (e.g. 32-bit floats)."""
        cfg_obj = entry["cfg_obj"]
        for item in cfg_obj.knob_shim:
            default_val = entry["defaults"].get(item["path"])
            if default_val is None or item["value"] == default_val:
                continue
            fmt = item["inst"].format
            default_bin = fmt.object_to_binary(fmt.string_to_object(default_val))
            if fmt.object_to_binary(item["inst"].value) == default_bin:
                item["value"] = cfg_obj.set_item_value(default_val, item)

    def load_delta_csv_bytes(self, raw_bytes):
        """Apply a delta CSV file across all loaded XML configs."""
        tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".csv", delete=False)
        tmp.write(raw_bytes)
        tmp.close()
        self.temp_files.append(tmp.name)

        updated_total = 0
        with self.lock:
            for entry in self.cfg_entries:
                updated_total += entry["cfg_obj"].override_default_value(tmp.name)
                self._restore_equivalent_defaults(entry)
        return updated_total

    def load_bin_bytes(self, raw_bytes):
        """Apply a .vl variable list binary across all loaded XML configs."""
        bin_data = bytearray(raw_bytes)
        with self.lock:
            for entry in self.cfg_entries:
                entry["cfg_obj"].load_default_from_bin(bin_data, True)
                self._restore_equivalent_defaults(entry)

    def load_svd_bytes(self, raw_bytes):
        """Apply a .svd settings file across all loaded XML configs."""
        tmp = tempfile.NamedTemporaryFile(mode="wb", suffix=".svd", delete=False)
        tmp.write(raw_bytes)
        tmp.close()
        self.temp_files.append(tmp.name)

        with self.lock:
            for entry in self.cfg_entries:
                entry["cfg_obj"].load_from_svd(tmp.name)
                self._restore_equivalent_defaults(entry)

    def export_artifact(self, kind):
        """Generate downloadable bytes and filename for bin, delta_bin, csv, full_csv, svd, or full_svd."""
        with self.lock:
            if not self.cfg_entries:
                raise RuntimeError("No XML configuration is loaded.")

            if kind == "bin":
                data = b"".join(
                    e["cfg_obj"].generate_binary_array(True) for e in self.cfg_entries
                )
                return "config_full.vl", "application/octet-stream", data

            if kind == "delta_bin":
                data = b"".join(
                    e["cfg_obj"].generate_delta_binary_array() for e in self.cfg_entries
                )
                return "config_delta.vl", "application/octet-stream", data

            if kind in ("csv", "full_csv"):
                full = kind == "full_csv"
                entry = self.cfg_entries[0]
                tmp = tempfile.NamedTemporaryFile(mode="w", suffix=".csv", delete=False)
                tmp.close()
                self.temp_files.append(tmp.name)
                self._write_csv(entry["cfg_obj"].schema, tmp.name, full, subknobs=False)
                with open(tmp.name, "rb") as fd:
                    data = fd.read()
                fname = "config_full.csv" if full else "config_delta.csv"
                return fname, "text/csv; charset=utf-8", data

            if kind in ("svd", "full_svd"):
                full = kind == "full_svd"
                settings = []
                for entry in self.cfg_entries:
                    cfg_obj = entry["cfg_obj"]
                    if full:
                        index = 0
                        uefi_var, name = cfg_obj.get_var_by_index(index)
                        while uefi_var is not None:
                            b64data = base64.b64encode(uefi_var).decode("utf-8")
                            settings.append((name, b64data))
                            index += 1
                            uefi_var, name = cfg_obj.get_var_by_index(index)
                    else:
                        new_data = cfg_obj.generate_binary_array(False)
                        name_arr, var_arr = cfg_obj.generate_delta_svd_from_bin(
                            entry["org_bin"], new_data
                        )
                        for idx in range(len(name_arr)):
                            b64data = base64.b64encode(var_arr[idx]).decode("utf-8")
                            settings.append((name_arr[idx], b64data))
                xml_str = _build_svd_xml(settings)
                fname = "config_full.svd" if full else "config_delta.svd"
                return fname, "application/xml; charset=utf-8", xml_str.encode("utf-8")

            raise ValueError(f"Unsupported export kind: {kind}")

    def runtime_load(self):
        """Read runtime UEFI variables from the live system into loaded configs."""
        self._require_runtime_access()
        with self.lock:
            xml_path = self.cfg_entries[-1]["path"]
        out_vl = "RuntimeVar.vl"
        status = self._uefi_read.read_all_uefi_vars(out_vl, xml_path)
        if status == -1:
            return f"No Config Var found on system; keeping values from {xml_path}."
        with open(out_vl, "rb") as fd:
            self.load_bin_bytes(fd.read())
        return f"Loaded runtime UEFI variables via {out_vl}."

    def runtime_save(self):
        """Write current configuration to live system UEFI variables and reload."""
        self._require_runtime_access()
        out_vl = "RuntimeVarToWrite.vl"
        with self.lock:
            bin_data = self.cfg_entries[-1]["cfg_obj"].generate_binary_array(True)
        with open(out_vl, "wb") as fd:
            fd.write(bin_data)
        rc = self._uefi_write.set_variable_from_file(out_vl, abort_when_failure=True)
        if rc == 0:
            raise RuntimeError("Set variable failed.")
        self.runtime_load()
        return f"Saved runtime variables to system ({out_vl}) and reloaded."

    def runtime_delete(self):
        """Delete all schema UEFI variables from the live system and reset to defaults."""
        self._require_runtime_access()
        with self.lock:
            xml_path = self.cfg_entries[-1]["path"]
        schema = self._schema_cls.load(xml_path)
        deleted = 0
        for knob in schema.knobs:
            rc = self._uefi_write.delete_var_by_guid_name(knob.name, knob.namespace)
            if rc != 0:
                deleted += 1
        self.reset_all()
        return f"Deleted {deleted}/{len(schema.knobs)} UEFI variables from system."

    def _require_runtime_access(self):
        """Verify runtime UEFI access prerequisites."""
        if not self.runtime_uefi_available:
            raise RuntimeError("edk2toollib is not installed; live UEFI variable access unavailable.")
        if not self.admin_mode:
            raise RuntimeError("Administrator/root privileges are required for runtime UEFI variables.")
        if not self.cfg_entries:
            raise RuntimeError("No XML configuration is loaded.")

    def _get_entry(self, file_id):
        """Look up a loaded XML entry by file_id."""
        for entry in self.cfg_entries:
            if entry["file_id"] == file_id:
                return entry
        raise KeyError(f"Unknown file_id: {file_id}")

    def cleanup(self):
        """Remove temporary files created during the session."""
        for path in self.temp_files:
            if os.path.exists(path):
                os.remove(path)


def build_allowed_hosts(bind_host, extra_hosts=()):
    """Return the lowercase host names accepted in the HTTP Host header."""
    allowed = set(LOOPBACK_HOSTS)
    if bind_host not in WILDCARD_HOSTS:
        allowed.add(bind_host.lower())
    for host in extra_hosts:
        allowed.add(host.lower())
    return allowed


def _parse_hostname(netloc):
    """Return the lowercase host name from a host[:port] string, or None if malformed."""
    try:
        return urllib.parse.urlsplit(f"//{netloc}").hostname
    except ValueError:
        return None


def make_handler(session, html_path, token, allowed_hosts):
    """Create an HTTP request handler that only serves trusted hosts and same-origin writes."""

    class ConfigWebHandler(BaseHTTPRequestHandler):
        """HTTP handler serving the single-page UI and JSON API."""

        def log_message(self, fmt, *args):
            """Suppress noisy per-request stderr logs unless needed."""
            return

        def _send_json(self, payload, status=200):
            """Send a UTF-8 JSON HTTP response."""
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_body(self):
            """Read the raw HTTP request body."""
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0:
                return b"{}"
            return self.rfile.read(length)

        def _host_error(self):
            """Return an error if the Host header is untrusted (blocks DNS rebinding)."""
            if _parse_hostname(self.headers.get("Host", "")) not in allowed_hosts:
                return "Host not allowed. Use --allowed-host to permit additional host names."
            return None

        def _write_error(self):
            """Return an error if a POST is cross-origin or lacks the session token."""
            origin = self.headers.get("Origin")
            if origin is not None:
                origin_netloc = origin.partition("://")[2]
                if origin_netloc.lower() != self.headers.get("Host", "").lower():
                    return "Cross-origin request blocked."
            supplied = self.headers.get(TOKEN_HEADER, "")
            if not secrets.compare_digest(supplied.encode("utf-8"), token.encode("utf-8")):
                return "Session expired or invalid. Refresh the page and try again."
            return None

        def do_GET(self):
            """Handle GET requests for the UI, state payload, and file exports."""
            error = self._host_error()
            if error:
                self._send_json({"ok": False, "error": error}, status=403)
                return

            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/", "/index.html"):
                html = html_path.read_text(encoding="utf-8")
                body = html.replace(TOKEN_PLACEHOLDER, token).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Frame-Options", "DENY")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path == "/api/state":
                self._send_json(session.get_state_payload())
                return

            if parsed.path == "/api/export":
                qs = urllib.parse.parse_qs(parsed.query)
                kind = qs.get("kind", ["csv"])[0]
                try:
                    fname, mime, data = session.export_artifact(kind)
                except Exception as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return

            self._send_json({"error": "Not found"}, status=404)

        def do_POST(self):
            """Handle POST requests for loading files, editing knobs, and runtime UEFI ops."""
            parsed = urllib.parse.urlparse(self.path)
            try:
                raw_body = self._read_body()
                error = self._host_error() or self._write_error()
                if error:
                    self._send_json({"ok": False, "error": error}, status=403)
                    return

                body = json.loads(raw_body.decode("utf-8"))
                if parsed.path == "/api/load-xml":
                    clear = bool(body.get("clear", False))
                    if "content" in body:
                        name = session.load_xml_content(
                            body.get("filename", "uploaded.xml"),
                            body["content"],
                            clear=clear,
                        )
                    else:
                        name = session.load_xml_path(body["path"], clear=clear)
                    self._send_json({"ok": True, "loaded": name, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/update-knob":
                    res = session.update_knob(int(body["file_id"]), body["path"], body["value"])
                    self._send_json({"ok": True, "result": res})
                    return

                if parsed.path == "/api/reset-knob":
                    res = session.reset_knob(int(body["file_id"]), body["path"])
                    self._send_json({"ok": True, "result": res})
                    return

                if parsed.path == "/api/reset-all":
                    count = session.reset_all()
                    self._send_json({"ok": True, "reset_count": count, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/load-csv":
                    raw = base64.b64decode(body["content_b64"])
                    updated = session.load_delta_csv_bytes(raw)
                    self._send_json({"ok": True, "updated_knobs": updated, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/load-bin":
                    raw = base64.b64decode(body["content_b64"])
                    session.load_bin_bytes(raw)
                    self._send_json({"ok": True, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/load-svd":
                    raw = base64.b64decode(body["content_b64"])
                    session.load_svd_bytes(raw)
                    self._send_json({"ok": True, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/runtime/load":
                    msg = session.runtime_load()
                    self._send_json({"ok": True, "message": msg, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/runtime/save":
                    msg = session.runtime_save()
                    self._send_json({"ok": True, "message": msg, "state": session.get_state_payload()})
                    return

                if parsed.path == "/api/runtime/delete":
                    msg = session.runtime_delete()
                    self._send_json({"ok": True, "message": msg, "state": session.get_state_payload()})
                    return

                self._send_json({"error": "Not found"}, status=404)
            except Exception as exc:
                self._send_json({"ok": False, "error": str(exc)}, status=400)

    return ConfigWebHandler


def _resolve_tools_dir(explicit_dir):
    """Locate SetupDataPkg\\Tools containing GenNCCfgData.py."""
    if explicit_dir:
        return Path(explicit_dir).resolve()
    here = Path(__file__).resolve().parent
    if (here / "GenNCCfgData.py").is_file():
        return here
    raise FileNotFoundError(
        "GenNCCfgData.py not found next to ConfigEditorWeb.py. Pass --tools-dir <SetupDataPkg\\Tools>."
    )


def main():
    """CLI entry point for ConfigEditorWeb."""
    parser = argparse.ArgumentParser(description="Web-based MU Config Editor")
    parser.add_argument("files", nargs="*", help="Optional initial .xml / .csv / .vl files")
    parser.add_argument("--tools-dir", default="", help="Path to SetupDataPkg\\Tools directory")
    parser.add_argument("--host", default="127.0.0.1", help="Bind host (default: 127.0.0.1)")
    parser.add_argument("--allowed-host", action="append", default=[],
                        help="Additional host name or IP accepted from browsers (repeatable)")
    parser.add_argument("--port", type=int, default=8765, help="Bind port (default: 8765)")
    parser.add_argument("--no-browser", action="store_true", help="Do not auto-open browser")
    args = parser.parse_args()

    tools_dir = _resolve_tools_dir(args.tools_dir)
    html_path = Path(__file__).resolve().parent / "config_editor_web.html"
    if not html_path.is_file():
        raise FileNotFoundError(f"Frontend HTML not found: {html_path}")

    session = ConfigSession(tools_dir)
    for file_arg in args.files:
        lower = file_arg.lower()
        if lower.endswith(".xml"):
            session.load_xml_path(file_arg, clear=False)
        elif lower.endswith(".csv"):
            with open(file_arg, "rb") as fd:
                session.load_delta_csv_bytes(fd.read())
        elif lower.endswith(".vl"):
            with open(file_arg, "rb") as fd:
                session.load_bin_bytes(fd.read())
        elif lower.endswith(".svd"):
            with open(file_arg, "rb") as fd:
                session.load_svd_bytes(fd.read())
        else:
            print(f"WARNING: Skipping unsupported file '{file_arg}'")

    allowed_hosts = build_allowed_hosts(args.host, args.allowed_host)
    if args.host not in LOOPBACK_HOSTS:
        print("WARNING: Listening beyond localhost. Anyone who can open this page can change settings.")
    handler_cls = make_handler(session, html_path, secrets.token_urlsafe(32), allowed_hosts)
    server = ThreadingHTTPServer((args.host, args.port), handler_cls)
    actual_port = server.server_address[1]
    url = f"http://{args.host}:{actual_port}/"
    print(f"MU Config Editor Web running at {url}")
    print(f"Tools dir: {tools_dir} | AdminMode: {session.admin_mode} | UEFI Runtime: {session.runtime_uefi_available}")
    sys.stdout.flush()

    if not args.no_browser:
        webbrowser.open(url)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        server.server_close()
        session.cleanup()


if __name__ == "__main__":
    main()
