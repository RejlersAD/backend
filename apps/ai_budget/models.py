"""AI budgets per enterprise project (USD), the spend ledger, threshold alerts and project-dedicated API keys."""
from django.conf import settings
from django.db import models


class ProjectAIBudget(models.Model):
    """What management allows a project to spend on AI. A blank cap means no cap of that kind."""
    project = models.OneToOneField('core.Project', on_delete=models.CASCADE, related_name='ai_budget')
    total_usd = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    monthly_usd = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    enabled = models.BooleanField(default=True)  # off = the caps are not enforced (spend is still recorded)
    notes = models.TextField(blank=True)
    revision = models.PositiveIntegerField(default=1)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


class AIBudgetChange(models.Model):
    """Who changed a budget, from what to what, and why (kept even if the project is deleted)."""
    project = models.ForeignKey('core.Project', null=True, on_delete=models.SET_NULL, related_name='+')
    project_code = models.CharField(max_length=50)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    actor_email = models.CharField(max_length=254, blank=True)
    before = models.JSONField(default=dict)
    after = models.JSONField(default=dict)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']


class AISpend(models.Model):
    """One AI call charged to a project (or unassigned when no enterprise project is involved). Append-only."""
    project = models.ForeignKey('core.Project', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    project_code = models.CharField(max_length=50, blank=True)
    ai_workspace_id = models.IntegerField(null=True, blank=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    source = models.CharField(max_length=40)  # e.g. radai-chat, line-list-vision
    provider = models.CharField(max_length=32)
    model = models.CharField(max_length=160, blank=True)
    tokens_input = models.PositiveIntegerField(default=0)
    tokens_output = models.PositiveIntegerField(default=0)
    cost_usd = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    dedicated_key = models.BooleanField(default=False)
    request_id = models.CharField(max_length=64, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['project', 'created_at'])]


class AIBudgetAlert(models.Model):
    """A threshold already announced for a project and period ('total' or 'YYYY-MM'), so it is sent once."""
    project = models.ForeignKey('core.Project', on_delete=models.CASCADE, related_name='+')
    period = models.CharField(max_length=7)
    threshold = models.PositiveSmallIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'period', 'threshold'], name='ai_budget_alert_once')]


class ProjectProviderKey(models.Model):
    """Restricts one provider credential to specific projects: only they use it, nobody else can."""
    credential = models.OneToOneField('core.AIProviderCredential', on_delete=models.CASCADE, related_name='project_assignment')
    projects = models.ManyToManyField('core.Project', related_name='dedicated_ai_keys', blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)
