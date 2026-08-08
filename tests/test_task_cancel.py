from models.task import Task
from services.task_service import cancel_task


class FakeQuery:
    def __init__(self, task):
        self.task = task

    def filter(self, *_args, **_kwargs):
        return self

    def order_by(self, *_args, **_kwargs):
        return self

    def all(self):
        return [self.task]


class FakeDB:
    def __init__(self, task):
        self.task = task

    def get(self, _model, _task_id):
        return self.task

    def query(self, _model):
        return FakeQuery(self.task)

    def commit(self):
        pass

    def refresh(self, _obj):
        pass


def test_cancel_task_marks_cancelled():
    task = Task(id="t1", agent="claude", prompt="hello", requester="tg:1", status="running")
    result = cancel_task(FakeDB(task), "tg:1", "t1")
    assert result is task
    assert task.status == "cancelled"
    assert task.error == "用户取消"
