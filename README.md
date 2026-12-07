# pairwise-global-search-aggregate

## 领域

应用开发

## 主题

本地与云端聚合搜索

## 说明

结果按统一排序、权限按过滤、索引按增量。

## 目录

- `desktop/__init__.py`
- `desktop/globalsearch.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_globalsearch.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
