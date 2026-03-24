import logging
from odoo import models, api

_logger = logging.getLogger(__name__)

# How many invoices to process per cron run (avoid timeout)
BATCH_SIZE = 50


class AccountMoveSend(models.AbstractModel):
    """
    Odoo 18: account.move.send is an AbstractModel (not TransientModel anymore).
    We inherit it the same way to intercept _call_web_service_before_invoice_pdf_render.
    """

    _inherit = 'account.move.send'

    def _call_web_service_before_invoice_pdf_render(self, invoices_data_web_service):
        """
        If triggered from POS context, skip synchronous ZATCA call.
        Invoices stay in 'to_send' state — cron picks them up.
        """
        if self.env.context.get('skip_zatca_edi_sync'):
            _logger.info(
                "ZATCA async [v18]: skipping synchronous EDI for %d invoice(s) — "
                "will be processed by cron.",
                len(invoices_data_web_service),
            )
            return  # skip — do NOT call super

        return super()._call_web_service_before_invoice_pdf_render(
            invoices_data_web_service
        )


class AccountMove(models.Model):
    """
    Odoo 18 async ZATCA cron processor.

    In v18, account.edi.document is REMOVED.
    EDI state is tracked directly on account.move via:
        - move.l10n_sa_edi_state  (field on the invoice)
    """

    _inherit = 'account.move'

    @api.model
    def _cron_process_zatca_edi(self):
        """
        Cron entry point for Odoo 18.

        Finds posted invoices where ZATCA EDI is still pending
        and processes them sequentially (one at a time) to guarantee
        no chain_index collision.
        """
        _logger.info("ZATCA async cron [v18]: starting run.")

        # In v18 l10n_sa_edi, the invoice has l10n_sa_edi_state field:
        # 'to_send'  → ready to submit but not yet sent
        # 'error'    → previous attempt failed (retry)
        pending_invoices = self.search([
            ('state', '=', 'posted'),
            ('move_type', 'in', ('out_invoice', 'out_refund')),
            ('l10n_sa_edi_state', 'in', ('to_send', 'error')),
        ], limit=BATCH_SIZE, order='id asc')

        if not pending_invoices:
            _logger.info("ZATCA async cron [v18]: no pending invoices found.")
            return

        _logger.info(
            "ZATCA async cron [v18]: found %d pending invoice(s).",
            len(pending_invoices),
        )

        success = 0
        errors = 0

        # Process ONE BY ONE — this is the critical part.
        # Sequential processing = no concurrent chain_index assignment = no lock collision.
        for invoice in pending_invoices:
            try:
                with self.env.cr.savepoint():
                    # v18: trigger EDI via action_process_edi_web_services
                    # which calls _l10n_sa_post_zatca_edi internally
                    invoice.action_process_edi_web_services()
                    success += 1
                    _logger.info(
                        "ZATCA async cron [v18]: invoice %s submitted OK.",
                        invoice.name,
                    )
            except Exception as e:
                errors += 1
                _logger.error(
                    "ZATCA async cron [v18]: failed invoice %s (id=%s). Error: %s",
                    invoice.name,
                    invoice.id,
                    str(e),
                )

        _logger.info(
            "ZATCA async cron [v18]: done. success=%d  errors=%d",
            success,
            errors,
        )
