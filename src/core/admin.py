import csv
from logging import getLogger
from typing import TYPE_CHECKING, Any, ClassVar

from django.contrib import admin, messages
from django.db import IntegrityError, models, transaction
from django.db.models import (
    Avg,
    Case,
    Count,
    F,
    FloatField,
    Q,
    QuerySet,
    TextField,
    Value,
    When,
)
from django.db.models.functions import Cast
from django.http import StreamingHttpResponse
from django.shortcuts import redirect
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html
from unfold.admin import ModelAdmin
from unfold.contrib.filters.admin import RelatedCheckboxFilter
from unfold.widgets import UnfoldAdminTextareaWidget

from core.benchmark import (
    BenchmarkExecutionError,
    check_judge,
    normalize_text,
    run_group_benchmark,
    run_group_empty_result,
    run_single_benchmark,
)
from core.models import Group, GroupItem, GroupLlmModel, Item, LlmModel, Result

if TYPE_CHECKING:
    from collections.abc import Iterator

    from django.http import HttpRequest
    from django.http.response import HttpResponse
    from django.urls.resolvers import URLPattern

logger = getLogger(__name__)


def generate_csv_response(
    model: models.Model,
    target_fields: set[str],
    queryset: QuerySet[Any],
    filename: str,
    *,
    bom: bool = False,
) -> StreamingHttpResponse:
    """QuerySetからストリーミングCSVレスポンスを生成する共通関数"""

    class Echo:
        @classmethod
        def write(cls, value: str) -> str:
            return value

    def stream() -> Iterator[str]:
        writer = csv.writer(Echo())
        if bom:
            yield "\xef\xbb\xbf"  # BOM
        yield writer.writerow(header)
        for obj in queryset.iterator():
            yield writer.writerow([getattr(obj, f) for f in columns])

    fields = model._meta.fields  # ruff:ignore[private-member-access]
    columns = [f.name for f in fields if f.name in target_fields]
    header = [f.verbose_name for f in fields if f.name in target_fields]
    response = StreamingHttpResponse(stream(), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


class BaseModelAdmin(ModelAdmin):
    """Textareaのサイズとpaddingを一律変更するための基底クラス"""

    formfield_overrides: ClassVar[dict] = {
        TextField: {"widget": UnfoldAdminTextareaWidget(attrs={"rows": 5, "cols": 80})},
    }


@admin.register(LlmModel)
class LlmModelAdmin(BaseModelAdmin):
    """LLMモデル"""

    list_display = (
        "name",
        "model",
        "base_url",
        "effort",
        "can_execute_python",
        "updated_at",
    )
    list_per_page = 20
    readonly_fields = ("updated_at", "created_at")
    list_filter = ("can_execute_python",)
    search_fields = ("name", "model", "base_url", "api_key_name")
    ordering = ("name", "model")
    actions = ("new_llm_model",)

    @admin.action(description="選択したLLMモデルを複製")
    def new_llm_model(self, request: HttpRequest, queryset: QuerySet[LlmModel]) -> HttpResponse | None:
        """選択したLLMモデルを複製"""
        if queryset.count() != 1:
            self.message_user(request, "1つだけ選択してください", level=messages.WARNING)
            return None

        src_llm_model = queryset.first()
        tgt_llm_model: LlmModel | None = None
        if src_llm_model:
            max_attempts = 100
            for i in range(max_attempts):
                name = f"{src_llm_model.name} copy {i + 1}"
                try:
                    tgt_llm_model = LlmModel.objects.create(
                        name=name,
                        model=src_llm_model.model,
                        base_url=src_llm_model.base_url,
                        api_key_name=src_llm_model.api_key_name,
                        can_execute_python=src_llm_model.can_execute_python,
                    )
                    break
                except IntegrityError:
                    continue

        if tgt_llm_model is None:
            self.message_user(request, "LLMモデルを複製できませんでした", level=messages.ERROR)
            return None

        self.message_user(request, "LLMモデルを複製しました", level=messages.SUCCESS)
        return redirect("admin:core_llmmodel_change", object_id=tgt_llm_model.id)


@admin.register(Item)
class ItemAdmin(BaseModelAdmin):
    """テスト項目"""

    list_display = ("name", "title", "display_accuracy", "updated_at")
    list_per_page = 20
    readonly_fields = ("updated_at", "created_at")
    search_fields = ("name", "problem", "answer")
    ordering = ("pk",)
    actions = ("new_group",)

    @classmethod
    @admin.display(description="正解率", ordering="accuracy_value")
    def display_accuracy(cls, obj: Item) -> str:
        v = "--" if obj.accuracy_value is None else f"{obj.accuracy_value:.1%}"
        return format_html('<span class="block text-right">{}</span>', v)

    @admin.action(description="選択したテスト項目で新しいグループを作成")
    def new_group(self, request: HttpRequest, queryset: QuerySet[Item]) -> HttpResponse | None:
        """選択したテスト項目で新しいグループを作成"""
        max_attempts = 100
        for i in range(max_attempts):
            name = f"New Group{i}"
            try:
                with transaction.atomic():
                    group = Group.objects.create(name=name)
                    objs = [GroupItem(group=group, item=item) for item in queryset]
                    GroupItem.objects.bulk_create(objs)
                break
            except IntegrityError:
                continue
        else:
            self.message_user(request, "新しいグループを作成できませんでした", level=messages.ERROR)
            return None

        self.message_user(request, "新しいグループを作成しました", level=messages.SUCCESS)
        return redirect("admin:core_group_change", object_id=group.id)

    def get_queryset(self, request: HttpRequest) -> QuerySet[Item]:
        queryset = super().get_queryset(request)
        return queryset.annotate(
            total_result_count=Count("results"),
            judged_correct_count=Count("results", filter=Q(results__judge=True)),
        ).annotate(
            accuracy_value=Case(
                When(total_result_count=0, then=Value(None)),
                default=Cast(F("judged_correct_count"), FloatField()) / Cast(F("total_result_count"), FloatField()),
                output_field=FloatField(),
            ),
        )


class GroupLlmModelInline(admin.TabularInline):
    """テストグループとLLMモデル"""

    model = GroupLlmModel
    autocomplete_fields = ("llm_model",)
    readonly_fields = ("updated_at", "created_at")

    @classmethod
    def get_extra(cls, request: HttpRequest, obj: LlmModel | None = None, **_kwargs: Any) -> int:  # ruff: ignore[unused-class-method-parameter]
        return int(obj is None)


class GroupItemInline(admin.TabularInline):
    """テストグループとテスト項目"""

    model = GroupItem
    extra = 0
    autocomplete_fields = ("item",)
    readonly_fields = ("updated_at", "created_at")


@admin.register(Group)
class GroupAdmin(BaseModelAdmin):
    """テストグループ"""

    list_display = (
        "name",
        "llm_model_count",
        "item_count",
        "updated_at",
        "display_run",
    )
    list_per_page = 20
    readonly_fields = ("updated_at", "created_at")
    search_fields = ("name",)
    ordering = ("name",)
    inlines = (GroupLlmModelInline, GroupItemInline)
    actions = ("run_benchmark", "run_empty_result")

    def get_urls(self) -> list[URLPattern]:
        """管理画面用の追加URLを返す"""
        urls = super().get_urls()
        custom_urls = [
            path(
                "<int:object_id>/run-benchmark/",
                self.admin_site.admin_view(self.run_benchmark_view),
                name="core_group_run_benchmark",
            ),
        ]
        return custom_urls + urls

    def get_queryset(self, request: HttpRequest) -> QuerySet[Group]:
        """一覧表示用のクエリセットを取得する"""
        queryset = super().get_queryset(request)
        return queryset.annotate(
            llm_model_count=Count("group_llm_models", distinct=True),
            item_count=Count("group_items", distinct=True),
        )

    @classmethod
    @admin.display(description="LLM数", ordering="llm_model_count")
    def llm_model_count(cls, obj: Group) -> str:
        """グループ内のLLM数を返す"""
        return format_html('<span class="block text-right">{}</span>', int(obj.llm_model_count))

    @classmethod
    @admin.display(description="項目数", ordering="item_count")
    def item_count(cls, obj: Group) -> str:
        """グループ内のテスト項目数を返す"""
        return format_html('<span class="block text-right">{}</span>', int(obj.item_count))

    @classmethod
    @admin.display(description="実行")
    def display_run(cls, obj: Group) -> str:
        """実行のリンク"""
        url = reverse("admin:core_group_run_benchmark", args=(obj.pk,))
        return format_html('<a href="{}">実行</a>', url)

    def run_benchmark_view(self, request: HttpRequest, object_id: int) -> HttpResponse:
        """指定グループのベンチマークを実行する"""
        queryset = self.get_queryset(request).filter(pk=object_id)
        response = self.run_benchmark(request, queryset)
        return response or redirect("admin:core_group_changelist")

    @admin.action(description="選択したテストグループでベンチマークを実行")
    def run_benchmark(self, request: HttpRequest, queryset: QuerySet[Group]) -> HttpResponse | None:
        """選択したテストグループでベンチマークを実行"""
        try:
            summary = run_group_benchmark([*queryset])
        except BenchmarkExecutionError as exc:
            self.message_user(request, str(exc), level=messages.ERROR)
            return None

        if summary.created_results == 0 and summary.failed_requests == 0:
            self.message_user(request, "実行対象のテスト項目がありません。", level=messages.WARNING)
            return None

        if summary.failed_requests:
            self.message_user(
                request,
                f"ベンチマークを実行しました。全 {summary.created_results} 件中、失敗 {summary.failed_requests} 件",
                level=messages.WARNING,
            )
        else:
            self.message_user(request, f"ベンチマークを実行しました。全 {summary.created_results} 件")

        query: dict[str, int] = {}
        if queryset.count() == 1:
            query["group__id__exact"] = queryset.first().id
        return redirect(reverse("admin:core_result_changelist", query=query))

    @admin.action(description="選択したテストグループで空の結果を作成")
    def run_empty_result(self, request: HttpRequest, queryset: QuerySet[Group]) -> HttpResponse | None:
        """選択したテストグループで空の結果を作成"""
        results = run_group_empty_result([*queryset])
        self.message_user(request, f"空の結果を作成しました。全 {len(results)} 件")
        query: dict[str, int] = {}
        if queryset.count() == 1:
            query["group__id__exact"] = queryset.first().id
        return redirect(reverse("admin:core_result_changelist", query=query))


@admin.register(Result)
class ResultAdmin(BaseModelAdmin):
    """テスト結果"""

    list_display = (
        "group",
        "item",
        "llm_model",
        "judge",
        "display_exec_time",
        "tool_calls",
        "updated_at",
    )
    list_per_page = 20
    readonly_fields = ("updated_at", "created_at")
    list_filter_submit = True  # Falseにするとフィルターを常に表示
    list_filter = (
        ("llm_model", RelatedCheckboxFilter),
        ("group", RelatedCheckboxFilter),
        "judge",
    )
    search_fields = ("group__name", "item__name", "llm_model__name", "llm_model__model")
    autocomplete_fields = ("group", "item", "llm_model")
    change_list_template = "admin/core/result/change_list.html"
    actions = ("download_csv", "new_group", "run_benchmark", "run_check_judge")

    @classmethod
    def _summary_by_dimension(cls, queryset: QuerySet[Result], label_field: str) -> list[dict[str, object]]:
        """指定軸ごとに結果を集計する。"""
        all_combo_rows = queryset.values("group_id", "item_id", label_field).annotate(
            success=Avg("judge"),
            avg_exec_time=Avg("exec_time"),
        )
        per_combo_rows = (
            queryset.filter(judge__isnull=False)
            .values("group_id", "item_id", label_field)
            .annotate(
                success=Avg("judge"),
                avg_exec_time=Avg("exec_time"),
                avg_tool_calls=Avg("tool_calls"),
            )
        )
        summary_map: dict[str, dict[str, float | int]] = {}
        for row in all_combo_rows:
            label = str(row[label_field])
            summary = summary_map.setdefault(
                label,
                {
                    "total": 0,
                    "executed_total": 0,
                    "unexecuted_total": 0,
                    "success": 0.0,
                    "exec_time_sum": 0.0,
                    "tool_calls_sum": 0.0,
                },
            )
            summary["total"] += 1
            if row["success"] is None:
                summary["unexecuted_total"] += 1

        for row in per_combo_rows:
            label = str(row[label_field])
            summary = summary_map.setdefault(
                label,
                {
                    "total": 0,
                    "executed_total": 0,
                    "unexecuted_total": 0,
                    "success": 0.0,
                    "exec_time_sum": 0.0,
                    "tool_calls_sum": 0.0,
                },
            )
            summary["executed_total"] += 1
            summary["success"] += float(row["success"] or 0.0)
            summary["exec_time_sum"] += float(row["avg_exec_time"] or 0.0)
            summary["tool_calls_sum"] += float(row["avg_tool_calls"] or 0.0)

        summary_rows: list[dict[str, object]] = []
        for label, summary in summary_map.items():
            total = int(summary["total"])
            executed_total = int(summary["executed_total"])
            unexecuted_total = int(summary["unexecuted_total"])
            success = float(summary["success"])
            avg_exec_time = (float(summary["exec_time_sum"]) / executed_total) if executed_total else 0.0
            avg_tool_calls = (float(summary["tool_calls_sum"]) / executed_total) if executed_total else 0.0
            summary_rows.append(
                {
                    "label": label,
                    "total": executed_total,
                    "success": success,
                    "accuracy": (success / executed_total * 100.0) if executed_total else 0.0,
                    "unexecuted_ratio": (unexecuted_total / total * 100.0) if total else 0.0,
                    "avg_exec_time": avg_exec_time,
                    "avg_tool_calls": avg_tool_calls,
                },
            )

        summary_rows.sort(
            key=lambda row: (
                -float(row["success"]),
                float(row["avg_exec_time"]),
                str(row["label"]),
            )
        )
        return summary_rows

    @classmethod
    def summary_by_llm(cls, queryset: QuerySet[Result]) -> list[dict[str, object]]:
        """指定クエリの結果をLLM単位で集計する。"""
        return cls._summary_by_dimension(queryset, "llm_model__name")

    @classmethod
    def summary_by_group(cls, queryset: QuerySet[Result]) -> list[dict[str, object]]:
        """指定クエリの結果をグループ単位で集計する。"""
        return cls._summary_by_dimension(queryset, "group__name")

    def changelist_view(self, request: HttpRequest, extra_context: dict[str, str] | None = None) -> HttpResponse:
        """一覧画面に集計サマリーを追加する。"""
        response = super().changelist_view(request, extra_context=extra_context)
        context = getattr(response, "context_data", None)
        if context is None:
            return response

        changelist = context.get("cl")
        if changelist is None:
            return response

        filtered_results = changelist.queryset
        context["summary_all_by_llm"] = self.summary_by_llm(filtered_results)
        context["summary_all_by_group"] = self.summary_by_group(filtered_results)
        return response

    @classmethod
    @admin.display(ordering="exec_time", description="実行時間")
    def display_exec_time(cls, obj: Result) -> str:
        v = "--" if obj.exec_time is None else f"{obj.exec_time:.1f}"
        return format_html('<span class="block text-right">{}</span>', v)

    @admin.action(description="選択したテスト結果をCSVでダウンロード")
    def download_csv(self, _request: HttpRequest, queryset: QuerySet[Result]) -> StreamingHttpResponse:  # ruff: ignore[unused-self]
        target_fields = {"group", "item", "llm_model", "result", "exec_time", "tool_calls", "judge"}
        return generate_csv_response(Result, target_fields, queryset, "result.csv")

    @admin.action(description="選択した中のテスト項目で新しいグループを作成")
    def new_group(self, request: HttpRequest, queryset: QuerySet[Result]) -> HttpResponse | None:
        """選択した中のテスト項目で新しいグループを作成"""
        item_ids = queryset.values_list("item_id", flat=True).distinct()
        max_attempts = 100
        for i in range(max_attempts):
            name = f"New Group{i}"
            try:
                with transaction.atomic():
                    group = Group.objects.create(name=name)
                    objs = [GroupItem(group=group, item_id=item_id) for item_id in item_ids]
                    GroupItem.objects.bulk_create(objs)
                break
            except IntegrityError:
                continue
        else:
            self.message_user(request, "新しいグループを作成できませんでした", level=messages.ERROR)
            return None

        self.message_user(request, "新しいグループを作成しました", level=messages.SUCCESS)
        return redirect("admin:core_group_change", object_id=group.id)

    @admin.action(description="選択したテスト結果を再実行")
    def run_benchmark(self, request: HttpRequest, queryset: QuerySet[Result]) -> None:
        """選択したテスト結果を再実行"""
        for result in queryset:
            answer = normalize_text(result.item.answer)
            try:
                result.result, result.exec_time, result.tool_calls = run_single_benchmark(
                    item=result.item, llm_model=result.llm_model
                )
                result.judge = check_judge(
                    result.item.answer_code,
                    result.item.re_output,
                    answer,
                    result.result,
                )
            except BenchmarkExecutionError as e:
                logger.warning("%s", e)
                result.result = ""
                result.exec_time = result.tool_calls = result.judge = None
            result.updated_at = timezone.now()
            result.save()
        self.message_user(request, f"{len(queryset)}件再実行しました")

    @admin.action(description="選択したテスト結果を再判定")
    def run_check_judge(self, request: HttpRequest, queryset: QuerySet[Result]) -> None:
        """選択したテスト結果を再判定"""
        results = [*queryset]
        for result in results:
            item = result.item
            answer = normalize_text(item.answer)
            result.judge = check_judge(item.answer_code, item.re_output, answer, result.result)
        Result.objects.bulk_update(results, ["judge"])
        queryset.update(updated_at=timezone.now())
        self.message_user(request, f"{len(queryset)}件再判定しました")
