import io
import logging
import traceback
import os
import sys
import mimetypes
import sqlite3
from http.cookies import SimpleCookie
from urllib.parse import unquote
import frappe
import frappe.auth
from frappe.app import application

class FrappeWSGIHandler:
    def __init__(self):
        self.bench_sites_path = os.environ.get("BENCH_SITES_PATH", "/home/pyodide/bench/sites")
        self.default_site = os.environ.get("FRAPPE_DEFAULT_SITE", "site1")
        self.cookie_jar = {}
        self.initialize_environment()

    def get_site_db_path(self, site_name):
        return os.path.join(self.bench_sites_path, site_name, "db", f"{site_name}.db")

    def refresh_app_state(self):
        """Invalidate app state without replacing Python or the session cookie jar."""
        import importlib
        from frappe.cache_manager import clear_controller_cache

        importlib.invalidate_caches()
        frappe.init(site=self.default_site, sites_path=self.bench_sites_path)
        frappe.connect()
        try:
            frappe.clear_cache()
            # Frappe normally invalidates controllers through Redis pub/sub.
            # Its background listener cannot run in this single-threaded worker.
            clear_controller_cache(site=self.default_site)
            frappe.db.commit()
        finally:
            frappe.destroy()

    def initialize_environment(self):
        """Bootstraps the Frappe environment when the worker starts."""
        # The package lives outside a conventional Bench apps/ tree, so Frappe
        # cannot infer the asset/locale root from frappe.__file__.
        os.environ["FRAPPE_BENCH_ROOT"] = os.path.dirname(self.bench_sites_path)
        if os.path.exists(self.bench_sites_path):
            os.chdir(self.bench_sites_path)
        os.environ["SITES_PATH"] = self.bench_sites_path
        os.environ["FRAPPE_SITE"] = self.default_site
        logging.getLogger("sqlglot").setLevel(logging.ERROR)

        frappe.init(site=self.default_site, sites_path=self.bench_sites_path)
        frappe.connect()
        try:
            # The playground serves a single browser-local origin with no server,
            # so CSRF validation is bypassed by default. Gate it on the site config
            # so a derived deployment cannot inherit the bypass silently.
            if frappe.conf.get("ignore_csrf"):
                def bypass_csrf(*args, **kwargs): return True
                frappe.auth.validate_csrf_token = bypass_csrf
            else:
                print("[playground] CSRF validation is ACTIVE (ignore_csrf is not set).")
        finally:
            frappe.destroy()

    def serve_static_file(self, req, site_name):
        """Serve a static file directly from Pyodide's MEMFS."""
        try:
            public_root = os.path.realpath(os.path.join(self.bench_sites_path, site_name, "public"))
            relative_path = unquote(req["path"]).lstrip("/")
            file_path = os.path.realpath(os.path.join(public_root, relative_path))
            if os.path.commonpath([public_root, file_path]) != public_root:
                return {"status": 403, "headers": [], "body": b"Forbidden"}
            with open(file_path, "rb") as f:
                content = f.read()
            mime_type, _ = mimetypes.guess_type(file_path)
            return {
                "status": 200,
                "headers": [("Content-Type", mime_type or "application/octet-stream")],
                "body": content
            }
        except FileNotFoundError:
            print(f"WSGI Static 404: {file_path}")
            return {"status": 404, "headers": [], "body": b"File not found in MEMFS"}
        except Exception as e:
            tb = traceback.format_exc()
            print(f"WSGI Static 500 Exception: {tb}")
            return {"status": 500, "headers": [], "body": tb.encode("utf-8")}

    def build_wsgi_environ(self, req, site_name):
        """Constructs the WSGI environment dictionary from the JS request payload."""
        # We must properly format the browser-sent cookies alongside our Pyodide-internal cookie_jar
        _browser_cookies = req.get("headers", {}).get("cookie", "") or ""
        _parsed = SimpleCookie()
        if _browser_cookies:
            try:
                _parsed.load(_browser_cookies)
            except Exception:
                pass

        for k, v in self.cookie_jar.items():
            _parsed[k] = v

        _all_cookies = "; ".join(f"{k}={m.value}" for k, m in _parsed.items())

        environ = {
            "REQUEST_METHOD": req["method"],
            "PATH_INFO": unquote(req["path"]),
            "QUERY_STRING": req.get("query", ""),
            "RAW_URI": req["path"] + (("?" + req["query"]) if req.get("query") else ""),
            "REQUEST_URI": req["path"] + (("?" + req["query"]) if req.get("query") else ""),
            "SERVER_NAME": site_name,
            "SERVER_PORT": "8000",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "HTTP_HOST": site_name,
            "HTTP_COOKIE": _all_cookies,
            "wsgi.version": (1, 0),
            "wsgi.url_scheme": "http",
            "wsgi.errors": sys.stderr,
            "wsgi.multithread": False,
            "wsgi.multiprocess": False,
            "wsgi.run_once": False,
        }

        for k, v in req.get("headers", {}).items():
            k_lower = k.lower()
            if k_lower == "content-type":
                environ["CONTENT_TYPE"] = str(v)
            elif k_lower == "content-length":
                environ["CONTENT_LENGTH"] = str(v)
            else:
                key = "HTTP_" + k.replace("-", "_").upper()
                if key not in environ:
                    environ[key] = str(v)

        # Ensure body data is correctly converted from JS proxies to Python bytes
        body_data = req.get("body", b"")
        if isinstance(body_data, str):
            body_data = body_data.encode("utf-8")
        elif hasattr(body_data, "to_py"):
            body_data = bytes(body_data.to_py())
        elif not isinstance(body_data, bytes):
            body_data = bytes(body_data)

        environ["wsgi.input"] = io.BytesIO(body_data)

        if req["method"] in ["POST", "PUT", "PATCH"]:
            if "CONTENT_TYPE" not in environ:
                environ["CONTENT_TYPE"] = "application/x-www-form-urlencoded"
            environ["CONTENT_LENGTH"] = str(len(body_data))

        return environ

    def execute_frappe_app(self, environ):
        """Executes Frappe's WSGI application and returns the status, headers, and body."""
        _status = "500 Internal Server Error"
        _headers = []

        def start_response(status, response_headers, exc_info=None):
            nonlocal _status, _headers
            _status = status
            _headers = response_headers
            return lambda body_data: None

        req = {
            "path": environ.get("PATH_INFO", ""),
        }
        body_parts = []
        user_id = "Guest"
        try:
            result_iter = application(environ, start_response)
            
            # Extract returned Set-Cookie headers into the instance cookie jar for persistence across reloads
            for k, v in _headers:
                if k.lower() == "set-cookie":
                    parts = v.split(";")
                    if parts:
                        kv = parts[0].split("=", 1)
                        if len(kv) == 2:
                            self.cookie_jar[kv[0].strip()] = kv[1].strip()

            # Pyodide cannot return generator/iterable wrappers across the JS boundary easily,
            # so we must exhaust the WSGI iterable and join the byte chunks manually here.
            for chunk in result_iter:
                if isinstance(chunk, str):
                    body_parts.append(chunk.encode("utf-8"))
                elif not isinstance(chunk, bytes):
                    body_parts.append(bytes(chunk))
                else:
                    body_parts.append(chunk)

            user_id = str(getattr(frappe.session, "user", "Guest"))
            if not user_id or user_id == "Guest":
                # Some website responses tear down their request-local session
                # while their iterable is being exhausted. The persisted
                # Frappe cookie remains the authoritative browser identity.
                user_id = unquote(self.cookie_jar.get("user_id", "Guest")).strip('"')
            if hasattr(result_iter, "close"):
                result_iter.close()

            # 4. Check for critical lifecycle hooks BEFORE destroying Frappe context
            self.handle_setup_wizard_completion(req, _status, environ["SERVER_NAME"])

        except Exception as e:
            tb = traceback.format_exc()
            print("WSGI Exception:", tb)
            _status = "500 Internal Server Error"
            _headers = [("Content-Type", "text/plain")]
            body_parts = [tb.encode("utf-8")]
        finally:
            frappe.destroy()

        # Frappe exposes this non-sensitive cookie to frontend code. Browser
        # playgrounds keep cookies isolated in the runtime, so pass only the
        # current UI identity to the scoped HTML compatibility layer.
        user_id = user_id.replace("\r", "").replace("\n", "")
        _headers.append(("X-Playground-User-Id", user_id))

        return _status, _headers, b"".join(body_parts)

    def handle_setup_wizard_completion(self, req, status, site_name):
        """Persists Frappe setup state securely to SQLite when the setup wizard finishes."""
        if req["path"] == "/api/method/frappe.desk.page.setup_wizard.setup_wizard.setup_complete" and status.startswith("2"):
            from site_ops import mark_setup_complete
            mark_setup_complete(self.get_site_db_path(site_name))

    def handle_request(self, req):
        """Main WSGI entrypoint from the Pyodide/JS bridge."""
        if hasattr(req, "to_py"):
            req = req.to_py()
            
        site_name = req.get("site", self.default_site)

        # 1. Handle Static Files
        if req["path"].startswith("/files/"):
            return self.serve_static_file(req, site_name)

        # 2. Re-init Frappe environment variables per request
        if os.path.exists(self.bench_sites_path):
            os.chdir(self.bench_sites_path)
        os.environ["SITES_PATH"] = self.bench_sites_path
        os.environ["FRAPPE_SITE"] = site_name

        # 3. Build Environment & Execute
        environ = self.build_wsgi_environ(req, site_name)
        _status, _headers, body_bytes = self.execute_frappe_app(environ)

        # 4. Return JSON-serializable response to Javascript
        try:
            status_code = int(_status.split(" ")[0])
        except (ValueError, IndexError):
            print(f"WSGI Warning: Invalid status string '{_status}', defaulting to 500.")
            status_code = 500
            
        if status_code >= 500:
            print(f"WSGI 500 Error Body for {req['path']}: {body_bytes.decode('utf-8', errors='replace')}")
            
        return {
            "status": status_code,
            "headers": _headers,
            "body": body_bytes
        }


# Instantiate the global handler
_handler = FrappeWSGIHandler()

# Expose the top-level function for JS interop
def handle_request(req):
    return _handler.handle_request(req)
