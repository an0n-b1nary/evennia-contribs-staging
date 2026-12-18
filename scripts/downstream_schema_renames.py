# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026, an0n-b1nary. See LICENSE for full terms.
"""Model renames that upgrade checks accept as the same data under a new name.

A Django ``RenameModel`` renames the model's default table and, through
``migrate``'s ``RenameContentType``, its ``django_content_type`` row. Both the
downstream snapshot gate and the populated upgrade runners read this one map.
Its name keeps it inside ``downstream_gate.driver_identity``.
"""

# (app_label, old model) -> new model, all lower case as Django stores them.
RENAMED_MODELS = {("evennia_boards", "postreadsuppression"): "postreadreceipt"}

# Default table names: <app_label>_<model>.
RENAMED_TABLES = {f"{app}_{old}": f"{app}_{new}" for (app, old), new in RENAMED_MODELS.items()}
