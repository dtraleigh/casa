/* Casa video pipeline: the review page's map, a pin where the video was
 * taken, for a quick look before Publish.
 *
 * Leaflet, with OpenStreetMap's tiles. Zoom with + and −, a double-click or a
 * pinch. The mouse wheel zooms only once the map has been clicked, so
 * scrolling down the page doesn't zoom it by accident. If Leaflet didn't
 * load, the map's box goes away and the coordinates above it remain.
 */
(function () {
    'use strict';

    var box = document.getElementById('vp-map');
    if (!box) return;
    if (!window.L) {
        box.hidden = true;
        return;
    }

    var at = [Number(box.dataset.lat), Number(box.dataset.lon)];
    var map = window.L.map(box, { scrollWheelZoom: false }).setView(at, 15);
    window.L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 19,
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors',
        // Casa's pages send other sites no Referer (Django's default policy),
        // and OpenStreetMap's tile usage policy asks web pages for one. This
        // sends only Casa's address, never the page's path.
        referrerPolicy: 'strict-origin-when-cross-origin',
    }).addTo(map);
    window.L.marker(at, { alt: 'Where the video was taken', keyboard: false }).addTo(map);

    map.on('focus', function () { map.scrollWheelZoom.enable(); });
    map.on('blur', function () { map.scrollWheelZoom.disable(); });
})();
