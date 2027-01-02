from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("codebase", "0007_merge_history")]

    operations = [
        # Without a default, rolling back couldn't add the column to a table that holds rows.
        migrations.AlterField(
            model_name="historymergerequest",
            name="source_branch",
            field=models.CharField(default="", max_length=255, verbose_name="source branch"),
        ),
        migrations.RemoveField(model_name="historymergerequest", name="source_branch"),
        migrations.RemoveField(model_name="historymergerequest", name="title"),
        migrations.AddField(
            model_name="platformaccount",
            name="removed_at",
            field=models.DateTimeField(
                blank=True,
                help_text="When an operator removed the person from the history.",
                null=True,
                verbose_name="removed at",
            ),
        ),
        migrations.AddField(
            model_name="platformaccount",
            name="address_codes",
            field=models.JSONField(
                blank=True,
                default=list,
                help_text="What DAIV recognizes the commits of a removed person by.",
                verbose_name="address codes",
            ),
        ),
        migrations.AddField(
            model_name="mergerequestauthorship",
            name="counts_as_person",
            field=models.BooleanField(
                blank=True,
                help_text="Set where removing a person would have changed the answer; empty works it out when read.",
                null=True,
                verbose_name="counts as a person's",
            ),
        ),
    ]
