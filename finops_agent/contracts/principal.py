"""Who is asking, and which departments and projects they may see.

The scope is looked up server-side from the verified identity. The model can
read it but nothing the model outputs can change it.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict

Role = Literal["finance_analyst", "cloud_engineer", "manager", "admin"]


class DataScope(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    all_data: bool = False
    department_codes: tuple[str, ...] = ()
    project_ids: tuple[str, ...] = ()

    @property
    def is_empty(self) -> bool:
        return not self.all_data and not self.department_codes and not self.project_ids

    def allows_department(self, department_code: str) -> bool:
        return self.all_data or department_code in self.department_codes

    def allows_project(self, project_id: str, department_code: str | None) -> bool:
        if self.all_data or project_id in self.project_ids:
            return True
        return department_code is not None and department_code in self.department_codes


class Principal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    user_id: str
    role: Role
    scope: DataScope
    groups: tuple[str, ...] = ()
