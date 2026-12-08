(function () {
    'use strict';
    var dialog = document.getElementById('session-confirm-dialog');
    if (!dialog || typeof dialog.showModal !== 'function') return;
    var title = document.getElementById('sessionDialogTitle');
    var description = document.getElementById('sessionDialogDescription');
    var confirm = dialog.querySelector('.flux-session-confirm-button');
    var pendingForm = null;
    var trigger = null;
    document.querySelectorAll('form[data-session-confirm]').forEach(function (form) {
        form.addEventListener('submit', function (event) {
            event.preventDefault();
            pendingForm = form;
            trigger = event.submitter || form.querySelector('button');
            if (form.dataset.sessionAll === 'true') {
                title.textContent = 'Keep this device. Close the rest.';
                description.textContent = 'All your other sessions will be signed out across every Flux project. You’ll stay connected here.';
                confirm.textContent = 'Sign out others';
            } else if (form.dataset.sessionCurrent === 'true') {
                title.textContent = 'Sign out of this device?';
                description.textContent = 'You’ll return to the sign-in page. Your other devices will stay connected.';
                confirm.textContent = 'Sign out here';
            } else {
                title.textContent = 'End this session?';
                description.textContent = form.dataset.sessionLabel + '. This session will need to sign in again to use any Flux project. You’ll stay connected here.';
                confirm.textContent = 'Sign out session';
            }
            dialog.returnValue = '';
            dialog.showModal();
        });
    });
    dialog.addEventListener('close', function () {
        var form = pendingForm;
        pendingForm = null;
        if (dialog.returnValue === 'signout' && form) {
            confirm.disabled = true;
            HTMLFormElement.prototype.submit.call(form);
        } else if (trigger) {
            trigger.focus();
        }
    });
}());
