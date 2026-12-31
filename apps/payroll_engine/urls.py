"""URL routing for the Payroll Engine.

Mounted at /api/v1/payroll-engine/ from config/urls.py.
"""
from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .views import (
    PayrollAdjustmentViewSet, PayrollEmployeeViewSet, PayrollRunViewSet,
    PayslipLineItemViewSet, PayslipViewSet, PayrollWorkflowLogViewSet,
    PayrollComparisonViewSet,
    catalog_view, engine_dashboard_summary, engine_payroll_analytics,
    valueframe_payroll_proposal, valueframe_payroll_send,
    attendance_summary,
)
from .pay_option_views import (
    company_cost_item, company_cost_list, company_costs, emiratisation, pay_option_proposal, pay_option_send,
    salary_advances,
)
from .compensation_views import cancel_compensation, employee_compensation
from .work_from_home_views import change_work_from_home, work_from_home
from .roster_check_views import roster_check, roster_check_decide
from .joiners_leavers_views import joiners_leavers
from .starting_salary_views import starting_salary, starting_salary_form

router = DefaultRouter()
router.register(r'employees',    PayrollEmployeeViewSet,    basename='payroll-employee')
router.register(r'runs',         PayrollRunViewSet,         basename='payroll-run')
router.register(r'payslips',     PayslipViewSet,            basename='payroll-payslip')
router.register(r'line-items',   PayslipLineItemViewSet,    basename='payroll-line-item')
router.register(r'adjustments',  PayrollAdjustmentViewSet,  basename='payroll-adjustment')
router.register(r'comparisons',  PayrollComparisonViewSet,  basename='payroll-comparison')
router.register(r'workflow-log', PayrollWorkflowLogViewSet, basename='payroll-workflow-log')

urlpatterns = [
    path('catalog/',           catalog_view,             name='payroll-engine-catalog'),
    path('dashboard-summary/', engine_dashboard_summary, name='payroll-engine-dashboard'),
    path('analytics/',         engine_payroll_analytics, name='payroll-engine-analytics'),
    path('attendance-summary/', attendance_summary,     name='payroll-engine-attendance-summary'),
    path('valueframe/<int:import_id>/proposal/', valueframe_payroll_proposal, name='payroll-engine-vf-proposal'),
    path('valueframe/<int:import_id>/send/',     valueframe_payroll_send,     name='payroll-engine-vf-send'),
    path('roster-check/',           roster_check,        name='payroll-engine-roster-check'),
    path('roster-check/<uuid:pk>/', roster_check_decide, name='payroll-engine-roster-check-decide'),
    path('runs/<int:pk>/joiners-leavers/', joiners_leavers, name='payroll-engine-joiners-leavers'),
    path('starting-salary/',               starting_salary_form, name='payroll-engine-starting-salary-form'),
    path('starting-salary/<int:user_id>/', starting_salary,      name='payroll-engine-starting-salary'),
    path('compensation/<uuid:employee_id>/', employee_compensation, name='payroll-engine-compensation'),
    path('compensation/records/<int:pk>/cancel/', cancel_compensation, name='payroll-engine-compensation-cancel'),
    # These must stay above the general pay option address
    path('pay-options/salary-advance/', salary_advances, name='payroll-engine-salary-advances'),
    path('pay-options/company-costs/',  company_costs,   name='payroll-engine-company-costs'),
    path('pay-options/company-costs/items/',          company_cost_list, name='payroll-engine-company-cost-list'),
    path('pay-options/company-costs/items/<int:pk>/', company_cost_item, name='payroll-engine-company-cost-item'),
    path('pay-options/emiratisation/',  emiratisation,   name='payroll-engine-emiratisation'),
    path('pay-options/work-from-home/',          work_from_home,        name='payroll-engine-work-from-home'),
    path('pay-options/work-from-home/<int:pk>/', change_work_from_home, name='payroll-engine-work-from-home-change'),
    path('pay-options/<slug:key>/',      pay_option_proposal, name='payroll-engine-pay-option'),
    path('pay-options/<slug:key>/send/', pay_option_send,     name='payroll-engine-pay-option-send'),
    path('', include(router.urls)),
]
