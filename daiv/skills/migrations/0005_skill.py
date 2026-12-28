import re

import django.core.validators
import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("skills", "0004_plugin_skill_invocations"),
    ]

    operations = [
        # Reversing adds the column back, which needs a default for the rows there are.
        migrations.AlterField(
            model_name="globalskill",
            name="checksum",
            field=models.CharField(default="", max_length=64, verbose_name="checksum"),
        ),
        migrations.RemoveField(model_name="globalskill", name="checksum"),
        migrations.RenameModel(old_name="GlobalSkill", new_name="Skill"),
        migrations.AlterModelOptions(
            name="skill", options={"ordering": ["name"], "verbose_name": "skill", "verbose_name_plural": "skills"}
        ),
        migrations.AlterField(
            model_name="skill",
            name="name",
            field=models.SlugField(
                max_length=80,
                validators=[django.core.validators.RegexValidator(regex=re.compile("^[a-z0-9][a-z0-9-]{0,62}$"))],
                verbose_name="name",
            ),
        ),
        migrations.AlterField(
            model_name="skill",
            name="uploaded_by",
            field=models.ForeignKey(  # ty: ignore[deprecated]
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="uploaded_skills",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="skill",
            name="scope",
            field=models.CharField(
                choices=[("global", "Global"), ("user", "Personal")],
                default="global",
                max_length=10,
                verbose_name="scope",
            ),
        ),
        migrations.AddField(
            model_name="skill",
            name="user",
            field=models.ForeignKey(  # ty: ignore[deprecated]
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="skills",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="skill", name="summary", field=models.TextField(blank=True, default="", verbose_name="summary")
        ),
        migrations.AddField(
            model_name="skill",
            name="status",
            field=models.CharField(
                choices=[("active", "Active"), ("disabled", "Disabled")],
                default="active",
                max_length=10,
                verbose_name="status",
            ),
        ),
        migrations.AddField(
            model_name="skill",
            name="archive_digest",
            field=models.CharField(blank=True, default="", max_length=96, verbose_name="archive digest"),
        ),
        migrations.AddField(
            model_name="skill",
            name="uploaded_at",
            field=models.DateTimeField(default=django.utils.timezone.now, verbose_name="uploaded at"),
        ),
        migrations.AddConstraint(
            model_name="skill",
            constraint=models.UniqueConstraint(
                condition=models.Q(("scope", "global")), fields=("name",), name="skill_global_name_unique"
            ),
        ),
        migrations.AddConstraint(
            model_name="skill",
            constraint=models.UniqueConstraint(fields=("user", "name"), name="skill_user_name_unique"),
        ),
        migrations.AddConstraint(
            model_name="skill",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("scope", "global"), ("user__isnull", True)),
                    models.Q(("scope", "user"), ("user__isnull", False)),
                    _connector="OR",
                ),
                name="skill_scope_user_shape",
            ),
        ),
        migrations.AddConstraint(
            model_name="skill",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["active", "disabled"])), name="skill_status_valid"
            ),
        ),
        migrations.AlterField(
            model_name="skillinvocation",
            name="source",
            field=models.CharField(
                choices=[
                    ("builtin", "Built-in"),
                    ("global", "Custom global"),
                    ("repo", "Per-repo"),
                    ("plugin", "Plugin"),
                    ("personal", "Personal"),
                    ("mounted", "Mounted"),
                ],
                max_length=16,
                verbose_name="source",
            ),
        ),
        migrations.AddField(
            model_name="skillinvocation",
            name="skill",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="invocations",
                to="skills.skill",
            ),
        ),
        migrations.AddField(
            model_name="skillinvocation",
            name="run_id",
            field=models.UUIDField(blank=True, null=True, verbose_name="run id"),
        ),
        migrations.AddField(
            model_name="skillinvocation",
            name="tool_call_id",
            field=models.CharField(blank=True, max_length=255, null=True, verbose_name="tool call id"),
        ),
        migrations.AddField(
            model_name="skillinvocation",
            name="plugin_id",
            field=models.BigIntegerField(blank=True, null=True, verbose_name="plugin id"),
        ),
        migrations.AddIndex(
            model_name="skillinvocation",
            index=models.Index(fields=["skill", "-created"], name="skillinvocation_skill_idx"),
        ),
        migrations.AddIndex(
            model_name="skillinvocation",
            index=models.Index(
                condition=models.Q(("plugin_id__isnull", False)),
                fields=["plugin_id", "name", "-created"],
                name="skillinvocation_plugin_idx",
            ),
        ),
    ]
