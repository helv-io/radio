// Luna JS service io.helv.radio.service: runs the local proxy for the Radio app.
"use strict";

var Service = require("webos-service");
var proxy = require("./proxy.js");

var service = new Service("io.helv.radio.service");

function reply(message) {
  proxy.start(function (err, port) {
    if (err) {
      message.respond({ returnValue: false, errorText: "proxy: " + err.message });
      return;
    }
    message.respond({ returnValue: true, port: port, url: "http://127.0.0.1:" + port + "/" });
  });
}

service.register("start", reply);
service.register("session", reply);
