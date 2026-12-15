"""Captive HTTP portal. Runs without privileges and never controls NetworkManager."""

import hmac
import secrets

from flask import Flask, abort, redirect, render_template, request
from onboarding_client import GATEWAY, PORT, request_setup
from waitress import serve

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 4096
TOKEN = secrets.token_urlsafe(24)


@app.after_request
def protect(response):
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'"})
    return response


@app.get("/", defaults={"path": ""})
@app.get("/<path:path>")
def setup(path):
    # Redirect probe domains to a single origin before displaying a credential form.
    if request.host != GATEWAY or path:
        return redirect(f"http://{GATEWAY}/", 302)
    try:
        state = request_setup("networks")
    except (OSError, ValueError):
        return render_template("setup.html", heading="Setup unavailable", message="Rejoin the PlaneSign setup network and try again.", back=True), 503
    networks = state["networks"]
    if "network" not in request.args:
        return render_template("setup.html", networks=networks, retry=state["retry"])
    if request.args["network"] == "other":
        return render_template("setup.html", ssid=None, token=TOKEN)

    # The scan is fixed while the hotspot is running. Keep network names out of URLs.
    index = request.args.get("network", type=int)
    if index is None or not 0 <= index < len(networks):
        return render_template("setup.html", heading="Network unavailable", message="Choose a network from the list and try again.", back=True), 400
    ssid, _, security = networks[index]
    if security is None:
        return render_template("setup.html", heading="Unsupported network", message="Choose an open network or one using WPA, WPA2 or WPA3 Personal.", back=True), 400
    return render_template("setup.html", ssid=ssid, security=security, token=TOKEN)


@app.post("/join")
def join():
    if request.host != GATEWAY or request.mimetype != "application/x-www-form-urlencoded" or not hmac.compare_digest(request.form.get("token", "").encode(), TOKEN.encode()):
        abort(403)
    try:
        result = request_setup("reserve", ssid=request.form.get("ssid", ""), password=request.form.get("password", ""), security=request.form.get("security", ""))
    except ValueError as exc:
        return render_template("setup.html", heading="Check your details", message=str(exc), back=True), 400
    except OSError:
        return render_template("setup.html", heading="Setup unavailable", message="Cannot contact the Wi-Fi setup service.", back=True), 503
    response = app.make_response(render_template("setup.html", heading="Connecting...", message="The setup network will disappear. Watch your sign for the result. If it can't connect, scan the same code to try again."))

    @response.call_on_close
    def confirm():
        # Do not take down the radio until the response is in the HTTP server's output buffer.
        try:
            request_setup("confirm", ticket=result["ticket"])
        except (ValueError, OSError):
            app.logger.error("Could not confirm the requested join; the setup hotspot remains available")

    return response


if __name__ == "__main__":
    serve(app, host=GATEWAY, port=PORT, threads=3, connection_limit=12, channel_timeout=15, max_request_body_size=4096, max_request_header_size=8192, clear_untrusted_proxy_headers=True)
