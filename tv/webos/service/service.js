// Luna JS service io.helv.radio.service: runs the local proxy for the Radio app.
"use strict";

var Service = require("webos-service");
var proxy = require("./proxy.js");

var service = new Service("io.helv.radio.service");

// The elevated Homebrew Channel runner exits a few seconds after the service goes
// idle, which took the proxy down with it: the login page stayed on screen but its
// QR polling could no longer reach Radio, so an approved sign-in was never claimed.
// Hold a Luna activity for as long as the proxy runs so the runner stays up.
var held = null, holding = false;
function hold() {
  var manager = service.activityManager;
  if (held || holding || !manager) return;
  holding = true;
  manager.create("radio-proxy", function (created) {
    holding = false;
    if (created && created.activityId) held = created;
    proxy.log && proxy.log("activity " + (held ? "held" : "not held"));
  });
}

function reply(message) {
  proxy.start(function (err, port) {
    if (err) {
      message.respond({ returnValue: false, errorText: "proxy: " + err.message });
      return;
    }
    hold();
    message.respond({ returnValue: true, port: port, url: "http://127.0.0.1:" + port + "/" });
  });
}

service.register("start", reply);
service.register("session", reply);
