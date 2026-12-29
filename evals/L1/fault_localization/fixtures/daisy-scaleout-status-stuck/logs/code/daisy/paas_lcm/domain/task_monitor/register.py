from paas_lcm.domain.task_monitor.recycler import system_mode
from paas_lcm.domain.task_monitor.recycler import silence_task
from paas_lcm.domain.task_monitor.recycler import cleanup_residual_resources
from paas_lcm.domain.task_monitor.recycler import openpalette_task
from paas_lcm.domain.task_monitor.recycler import template_exportation
from paas_lcm.domain.task_monitor.recycler import default_recycle_func
from paas_lcm.domain.task_monitor.recycler import paas_patch_nodes_task
from paas_lcm.domain.task_monitor.recycler import duration_estimate
from daisy import constant
from daisy import task_type

recyclers = {
    constant.PAAS_SYSTEM_MODE: system_mode.recycle_timeout_task,
    constant.SCALE_OUT: silence_task.recycle_timeout_silence_task,
    constant.CLEANUP_RESIDUAL_RESOURCE:
        cleanup_residual_resources.recycle_timeout_cleanup_task,
    constant.UPGRADE_OPENPALETTE: openpalette_task.recycle_timeout_tasks,
    constant.ROLLBACK_OPENPALETTE: openpalette_task.recycle_timeout_tasks,
    constant.TEMPLATE_EXPORTATION: template_exportation.recycle_timeout_task,
    task_type.MAJOR_OS_ROLLBACK: default_recycle_func,
    constant.NODE_PATCH_TASK: paas_patch_nodes_task.recycle_timeout_task,
    constant.PAAS_SILENCE_INSTALL: silence_task.recycle_timeout_pass_silence_task,
    constant.DURATION_ESTIMATE: duration_estimate.recycle_timeout_task
}
