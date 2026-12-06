"use strict";
(() => {
  // The development servers keep their own origins, just like the public services.
  const ports = {
    "postquantumbtc.org": "4173",
    "explorer.postquantumbtc.org": "8788",
    "wallet.postquantumbtc.org": "3000",
    "swap.postquantumbtc.org": "8080"
  };
  const local = ["localhost", "127.0.0.1", "[::1]"].includes(location.hostname);
  const site = document.querySelector(".site-header").dataset.siteHost;
  if (local && ports[site] === location.port) {
    for (const link of document.querySelectorAll('a[href^="https://"]:not([rel~="external"])')) {
      const url = new URL(link.href);
      if (!Object.hasOwn(ports, url.hostname)) continue;
      const port = ports[url.hostname];
      url.protocol = location.protocol;
      url.hostname = location.hostname;
      url.port = port;
      link.href = url.href;
    }
  }

  // Moving focus within a page must preserve private order fragments and wallet state.
  for (const link of document.querySelectorAll('.site-skip, .site-to-top, .site-menu a[href="#main"]')) {
    link.addEventListener("click", event => {
      if (event.button || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      const target = document.getElementById(link.hash.slice(1));
      if (!target) return;
      event.preventDefault();
      target.focus({preventScroll: true});
      target.scrollIntoView();
    });
  }
})();
