(function () {
  "use strict";

  function initVersionSwitcher() {
    var container = document.querySelector(".bfm-version-selector");
    var select = document.getElementById("bfm-version-select");
    if (!container || !select) {
      return;
    }

    var currentVersion = container.getAttribute("data-current-version") || "latest";
    var pageName = container.getAttribute("data-pagename") || "index.html";
    var contentRoot =
      document.documentElement.getAttribute("data-content_root") || "./";
    var siteRootRel = contentRoot + "../";
    var manifestUrl;
    try {
      manifestUrl = new URL(siteRootRel + "versions.json", window.location.href);
    } catch (_err) {
      return;
    }

    fetch(manifestUrl.toString(), { cache: "no-cache" })
      .then(function (resp) {
        if (!resp.ok) {
          throw new Error("versions.json not found");
        }
        return resp.json();
      })
      .then(function (data) {
        if (!data || !Array.isArray(data.versions) || data.versions.length === 0) {
          return;
        }
        select.innerHTML = "";
        var matchedCurrent = false;
        data.versions.forEach(function (entry) {
          var opt = document.createElement("option");
          opt.value = entry.name;
          opt.textContent = entry.label || entry.name;
          if (entry.name === currentVersion) {
            opt.selected = true;
            matchedCurrent = true;
          }
          select.appendChild(opt);
        });
        if (!matchedCurrent) {
          var fallback = document.createElement("option");
          fallback.value = currentVersion;
          fallback.textContent = currentVersion;
          fallback.selected = true;
          select.insertBefore(fallback, select.firstChild);
        }

        select.addEventListener("change", function () {
          var targetVer = select.value;
          if (!targetVer || targetVer === currentVersion) {
            return;
          }
          var targetPageUrl = new URL(
            siteRootRel + targetVer + "/" + pageName,
            window.location.href
          );
          var targetHomeUrl = new URL(
            siteRootRel + targetVer + "/index.html",
            window.location.href
          );
          fetch(targetPageUrl.toString(), { method: "HEAD" })
            .then(function (headResp) {
              window.location.href = headResp.ok
                ? targetPageUrl.toString()
                : targetHomeUrl.toString();
            })
            .catch(function () {
              window.location.href = targetHomeUrl.toString();
            });
        });
      })
      .catch(function () {
        // Local preview or single-version build without ../versions.json: keep default.
      });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initVersionSwitcher);
  } else {
    initVersionSwitcher();
  }
})();
