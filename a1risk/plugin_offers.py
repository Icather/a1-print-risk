"""Reviewed plugin releases. This local index never makes network requests."""

OFFERS = (
    {
        "manifest": {
            "api": 2,
            "description": "按设备状态和耗材匹配任务，集中查看进度、清盘提醒与打印记录。",
            "id": "a1_print_queue",
            "name": "队列管理",
            "ui": {"icon": "layers", "order": 10},
            "version": "2.0.0",
        },
        "repository": "Icather/a1-farm-plugin",
        "filename": "queue-manager-v2.0.0.a1plugin",
        "digest": "4e2b08094be77e7e968bbf7cd919599753856814c1d8c7c907f45eb4a4430aae",
    },
    {
        "manifest": {
            "api": 2,
            "description": "从切片库或预测结果选盘，设置份数、目标设备和打印前校准。",
            "id": "a1_print_orders",
            "name": "打印下单",
            "ui": {"formats": [".3mf"], "icon": "send", "order": 20, "prediction": "用这盘下单"},
            "version": "2.0.0",
        },
        "repository": "Icather/a1-farm-plugin",
        "filename": "print-orders-v2.0.0.a1plugin",
        "digest": "b7aa4b065f6c4f48e86781b0d56cc41c6706671bbd6b1c13f87cd1c1b0b3b2b9",
    },
)
