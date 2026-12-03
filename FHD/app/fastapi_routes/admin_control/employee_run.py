"""Compatibility exports; canonical admission lives in the application contract."""

from app.application.admin_control.employee_run import (
    EmployeeBackend,
    EmployeeRunner,
    EmployeeWork,
    employee_task_id,
    execute_admitted_employee,
    read_employee_receipt,
)

__all__ = [
    "EmployeeBackend",
    "EmployeeRunner",
    "EmployeeWork",
    "employee_task_id",
    "execute_admitted_employee",
    "read_employee_receipt",
]
