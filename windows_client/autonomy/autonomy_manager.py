"""
Windows 自主操纵管理器

整合 UI Automation 和输入模拟，提供高级自动化功能
"""

import logging
from typing import Dict, Any
from .ui_automation import UIAutomationWrapper
from .input_simulator import WHEEL_NOTCH, InputSimulator

logger = logging.getLogger(__name__)


class WindowsAutonomyManager:
    """Windows 自主操纵管理器"""
    
    def __init__(self):
        """初始化管理器"""
        try:
            self.uia = UIAutomationWrapper()
            self.simulator = InputSimulator()
            logger.info("Windows 自主操纵管理器初始化成功")
        except Exception as e:
            logger.error(f"Windows 自主操纵管理器初始化失败: {e}")
            raise
    
    def get_screen_state(self) -> Dict[str, Any]:
        """
        获取当前屏幕状态
        
        Returns:
            Dict: 屏幕状态，包含前台窗口的 UI 树
        """
        try:
            tree = self.uia.get_foreground_window_tree(max_depth=5)
            if tree:
                return {
                    'success': True,
                    'window_name': tree.name,
                    'ui_tree': tree.to_dict()
                }
            else:
                return {
                    'success': False,
                    'error': '没有找到前台窗口'
                }
        except Exception as e:
            logger.error(f"获取屏幕状态失败: {e}")
            return {
                'success': False,
                'error': str(e)
            }
    
    def execute_action(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """
        执行操作

        System API fast-path: actions that map directly to the Windows
        System API facade (launch_app, focus_window, close_window,
        get_clipboard, set_clipboard, send_notification) are attempted
        via the facade first.  All other actions fall through to the
        existing UIA / input-simulation path.

        Args:
            action: 操作描述，格式:
                {
                    'type': 'click' | 'type' | 'press_key' | 'find_and_click' | ...,
                    'params': {...}
                }

        Returns:
            Dict: 执行结果
        """
        # ----------------------------------------------------------------
        # System API fast-path for high-frequency structural actions
        # ----------------------------------------------------------------
        _SYSAPI_ACTIONS = {
            "launch_app", "launch",
            "focus_window", "focus",
            "close_window", "close",
            "get_clipboard", "set_clipboard",
            "send_notification",
            "open_file", "move_file", "delete_file",
            "list_processes", "kill_process",
            "enumerate_windows",
        }
        action_type = action.get('type', '')
        params = action.get('params', {})

        if action_type in _SYSAPI_ACTIONS:
            try:
                from core.system_api.windows_system_api import (  # type: ignore[import]
                    get_windows_system_api,
                )
                facade = get_windows_system_api()
                if facade.is_available:
                    resp = facade.dispatch(action_type, params)
                    if resp.handled:
                        return {
                            'success': resp.success,
                            'error': resp.error,
                            'via': 'system_api',
                            **resp.data,
                        }
            except Exception as _sapi_err:
                logger.debug("autonomy_manager | system_api fast-path error: %s", _sapi_err)

        # ----------------------------------------------------------------
        # Original UIA / input-simulation path
        # ----------------------------------------------------------------
        try:
            if action_type == 'click':
                return self._action_click(params)
            elif action_type == 'type':
                return self._action_type(params)
            elif action_type == 'press_key':
                return self._action_press_key(params)
            elif action_type == 'press_keys':
                return self._action_press_keys(params)
            elif action_type == 'find_and_click':
                return self._action_find_and_click(params)
            elif action_type == 'find_and_type':
                return self._action_find_and_type(params)
            elif action_type == 'scroll':
                return self._action_scroll(params)
            else:
                return {
                    'success': False,
                    'error': f'不支持的操作类型: {action_type}'
                }
        except LookupError as e:
            return {'success': False, 'error': str(e), 'action': action_type}
        except Exception as e:
            logger.error(f"执行操作失败: {e}")
            return {
                'success': False,
                'error': str(e)
            }
    
    def execute_task(self, task: Dict[str, Any]) -> Dict[str, Any]:
        """
        执行任务（包含多个操作）
        
        Args:
            task: 任务描述，格式:
                {
                    'name': '任务名称',
                    'actions': [action1, action2, ...]
                }
        
        Returns:
            Dict: 执行结果
        """
        try:
            task_name = task.get('name', 'Unknown Task')
            actions = task.get('actions', [])
            
            logger.info(f"开始执行任务: {task_name}")
            
            results = []
            for i, action in enumerate(actions):
                logger.info(f"执行操作 {i+1}/{len(actions)}: {action.get('type')}")
                result = self.execute_action(action)
                results.append(result)
                
                if not result.get('success'):
                    logger.error(f"操作 {i+1} 失败: {result.get('error')}")
                    return {
                        'success': False,
                        'error': f'操作 {i+1} 失败',
                        'failed_action': action,
                        'results': results
                    }
            
            logger.info(f"任务执行成功: {task_name}")
            return {
                'success': True,
                'results': results
            }
        except Exception as e:
            logger.error(f"执行任务失败: {e}")
            return {
                'success': False,
                'error': str(e)
            }
    
    def _action_click(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """执行点击操作"""
        x = params.get('x')
        y = params.get('y')
        button = params.get('button', 'left')
        double = params.get('double', False)
        
        success = self.simulator.click(x, y, button, double)
        return {
            'success': success,
            'action': 'click',
            'params': params
        }
    
    def _action_type(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """执行输入操作"""
        text = params.get('text', '')
        success = self.simulator.type_text(text)
        return {
            'success': success,
            'action': 'type',
            'params': params
        }
    
    def _action_press_key(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """执行按键操作"""
        key = params.get('key', '')
        
        success = self.simulator.press_key(key)
        return {
            'success': success,
            'action': 'press_key',
            'params': params
        }
    
    def _action_press_keys(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """执行组合键操作"""
        keys = params.get('keys', [])
        
        success = self.simulator.press_keys(keys)
        return {
            'success': success,
            'action': 'press_keys',
            'params': params
        }
    
    def _the_one(self, params: Dict[str, Any]) -> Any:
        """这一步说的是哪个控件;没有就抛 ``LookupError``,话是给模型看的。"""
        which = {k: str(params.get(k) or '') for k in ('ref', 'name', 'automation_id')}
        if not any(which.values()):
            raise LookupError('必须提供 ref、name 或 automation_id')
        element = self.uia.find(**which)
        if element is None:
            what = which['name'] or which['automation_id']
            raise LookupError(f'最前面的窗口里没有「{what}」了' if which['ref'] else f'最前面的窗口里没有叫「{what}」的')
        return element

    def _action_find_and_click(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """点这个控件:鼠标点得到就真的去点,点不到(滚出去了、被挡着)再直接按它。"""
        element = self._the_one(params)
        at = self.uia.point_of(element)
        success = self.simulator.click(*at) if at else self.uia.press(element)
        return {'success': success, 'error': '' if success else '它被挡着或不在屏幕上,点不到', 'action': 'find_and_click'}

    def _action_find_and_type(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """往这个框里打字:光标不在里面就先点它一下,再像人那样打。不整个换掉里面原有的。"""
        element = self._the_one(params)
        ready = element.CurrentHasKeyboardFocus
        if not ready and (at := self.uia.point_of(element)):
            ready = self.simulator.click(*at)
        success = bool(ready) and self.simulator.type_text(str(params.get('text') or ''))
        return {'success': success, 'error': '' if success else '没打进去', 'action': 'find_and_type'}

    def _action_scroll(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """滚轮。``clicks`` 是几格,负数往下(全仓库都这么说);``amount`` 是 Windows 的原始单位。"""
        if params.get('clicks') is not None:
            amount = int(params['clicks']) * WHEEL_NOTCH
        else:
            amount = int(params.get('amount', WHEEL_NOTCH))
        success = self.simulator.scroll(amount, params.get('x'), params.get('y'))
        return {'success': success, 'error': '' if success else '没滚动', 'action': 'scroll'}
