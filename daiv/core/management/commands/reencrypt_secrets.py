from __future__ import annotations

from typing import TYPE_CHECKING

from django.apps import apps
from django.core.management.base import BaseCommand

from cryptography.fernet import InvalidToken

from core.conf import settings as core_settings
from core.encryption import decrypt_value, encrypt_value, encryption_algorithm

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.db import models


def encrypted_columns() -> Iterator[tuple[type[models.Model], str]]:
    """Yield every ``_<name>_encrypted`` column, the storage convention of the encrypted-field descriptors."""
    for model in apps.get_models():
        for field in model._meta.concrete_fields:
            if field.name.startswith("_") and field.name.endswith("_encrypted"):
                yield model, field.attname


class Command(BaseCommand):
    help = (
        "Re-encrypt the secrets stored in the database with DAIV_ENCRYPTION_ALGORITHM. "
        "Safe to stop and run again: values already in that format are skipped."
    )

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true", help="Count the values to re-encrypt without writing.")

    def handle(self, *args, dry_run: bool = False, **options):
        target = core_settings.ENCRYPTION_ALGORITHM
        totals = {"re-encrypted": 0, "unreadable": 0, "changed concurrently": 0}

        for model, column in encrypted_columns():
            manager = model._base_manager
            rows = manager.exclude(**{f"{column}__isnull": True}).values_list("pk", column)
            for pk, ciphertext in rows.iterator(chunk_size=500):
                label = f"{model._meta.label}.{column} pk={pk}"
                try:
                    if encryption_algorithm(ciphertext) == target:
                        continue
                    plaintext = decrypt_value(ciphertext)
                except InvalidToken:
                    totals["unreadable"] += 1
                    self.stderr.write(f"Skipped {label}: cannot decrypt it with the current key.")
                    continue
                if dry_run:
                    totals["re-encrypted"] += 1
                    continue
                updated = manager.filter(pk=pk, **{column: ciphertext}).update(**{column: encrypt_value(plaintext)})
                totals["re-encrypted" if updated else "changed concurrently"] += 1

        verb = "Would re-encrypt" if dry_run else "Re-encrypted"
        summary = f"{verb} {totals['re-encrypted']} value(s) with {target}."
        if totals["unreadable"]:
            summary += f" {totals['unreadable']} value(s) could not be decrypted and were left as they are."
        if totals["changed concurrently"]:
            summary += f" {totals['changed concurrently']} value(s) changed while running; run the command again."
        self.stdout.write(self.style.SUCCESS(summary))
