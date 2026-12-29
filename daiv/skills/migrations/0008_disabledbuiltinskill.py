import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

import django_extensions.db.fields


class Migration(migrations.Migration):
    dependencies = [
        ("skills", "0007_import_uploaded_skills"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="DisabledBuiltinSkill",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                (
                    "created",
                    django_extensions.db.fields.CreationDateTimeField(auto_now_add=True, verbose_name="created"),
                ),
                (
                    "modified",
                    django_extensions.db.fields.ModificationDateTimeField(auto_now=True, verbose_name="modified"),
                ),
                ("name", models.CharField(max_length=255, unique=True, verbose_name="name")),
                (
                    "disabled_by",
                    models.ForeignKey(  # ty: ignore[deprecated]
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={
                "verbose_name": "disabled built-in skill",
                "verbose_name_plural": "disabled built-in skills",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("name", "plan"), _negated=True), name="skill_plan_always_on"
                    )
                ],
            },
        )
    ]
