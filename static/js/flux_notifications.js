(function () {
    'use strict';
    var root = document.querySelector('[data-notification-settings]');
    if (!root) return;
    var zone = document.getElementById('notificationTimeZone');
    var morning = document.getElementById('morningTime');
    var evening = document.getElementById('eveningTime');
    if (!zone || !morning || !evening) return;
    var saved = { zone: root.dataset.savedZone, morning: root.dataset.savedMorning, evening: root.dataset.savedEvening };
    var clock = root.querySelector('[data-local-clock]');
    var date = root.querySelector('[data-local-date]');
    var live = root.querySelector('[data-notification-live]');
    function updateClock() {
        try {
            var now = new Date();
            clock.textContent = new Intl.DateTimeFormat('en-GB', {timeZone: zone.value, hour: '2-digit', minute: '2-digit', hourCycle: 'h23'}).format(now);
            date.textContent = new Intl.DateTimeFormat('en-GB', {timeZone: zone.value, weekday: 'short', day: 'numeric', month: 'short', timeZoneName: 'short'}).format(now);
        } catch (error) { clock.textContent = '—'; date.textContent = 'Select a valid time zone'; }
    }
    function updatePreview() {
        var zoneDirty = zone.value !== saved.zone;
        var scheduleDirty = morning.value !== saved.morning || evening.value !== saved.evening;
        root.querySelector('[data-morning-preview]').textContent = morning.value || '—';
        root.querySelector('[data-evening-preview]').textContent = evening.value || '—';
        root.querySelector('[data-zone-preview]').textContent = zone.value || 'Select a time zone';
        root.querySelector('[data-notify-preview-state]').textContent = zoneDirty || scheduleDirty ? 'Preview · not saved' : 'Saved schedule';
        var zoneStatus = root.querySelector('[data-zone-save-state]');
        zoneStatus.textContent = zoneDirty ? 'Unsaved time zone' : 'Saved preference';
        zoneStatus.classList.toggle('is-dirty', zoneDirty);
        var scheduleStatus = root.querySelector('[data-schedule-save-state]');
        if (scheduleStatus) {
            scheduleStatus.textContent = scheduleDirty ? 'Unsaved briefing times' : 'Saved project schedule';
            scheduleStatus.classList.toggle('is-dirty', scheduleDirty);
        }
        evening.setCustomValidity(morning.value && morning.value === evening.value ? 'Choose two different briefing times.' : '');
        root.querySelectorAll('[data-morning][data-evening]').forEach(function (button) {
            button.setAttribute('aria-pressed', String(button.dataset.morning === morning.value && button.dataset.evening === evening.value));
        });
        updateClock();
    }
    zone.addEventListener('change', updatePreview);
    morning.addEventListener('input', updatePreview);
    evening.addEventListener('input', updatePreview);
    var deviceButton = root.querySelector('[data-use-device-zone]');
    try {
        var deviceZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
        if (Array.from(zone.options).some(function (option) {return option.value === deviceZone;})) {
            deviceButton.hidden = false;
            deviceButton.title = deviceZone;
            deviceButton.addEventListener('click', function () {
                zone.value = deviceZone;
                updatePreview();
                live.textContent = 'Device time zone selected: ' + deviceZone + '. Save time zone to apply it.';
            });
        }
    } catch (error) { /* The server-rendered time zone remains available. */ }
    var presets = root.querySelector('[data-schedule-presets]');
    if (presets && !morning.disabled) {
        presets.hidden = false;
        presets.querySelectorAll('button').forEach(function (button) {
            button.addEventListener('click', function () {
                morning.value = button.dataset.morning;
                evening.value = button.dataset.evening;
                updatePreview();
                live.textContent = 'Briefing times selected. Save briefing times to apply them to the project.';
            });
        });
    }
    var previewForm = root.querySelector('[data-notification-preview-form]');
    previewForm.addEventListener('submit', function () {
        var button = previewForm.querySelector('button');
        button.disabled = true;
        button.textContent = 'Sending preview…';
    });
    updatePreview();
    window.setInterval(updateClock, 30000);
    var errorSummary = root.querySelector('[data-notification-error]');
    if (errorSummary) errorSummary.focus();
}());
