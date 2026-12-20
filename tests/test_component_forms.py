"""组件表单动态节点、单选代理和真实提交值的端到端回归。"""

import pytest

from examples.functional_site import ORIGINAL, functional_site
from test_functional_flow import approve, propose
from test_query_testing import running_test
from webtest_atlas.functional_route import _matches


@pytest.mark.browser
@pytest.mark.parametrize("binding", ["declared", "unknown", "mismatch"])
def test_component_fields(tmp_path, monkeypatch, binding):
    """字段名来自组件声明。核实数字单选完整保存恢复，缺字段或提交冒用另一个字段时不放行。"""
    with functional_site() as site:
        site.state["category"] = 2
        original = site.state.copy()
        html = site.html

        def component(name):
            """同一业务字段每次生成新的节点编号，页面自行将选中项序列化为数字。"""
            page = html(name).replace("value=A ", "value=1 ").replace("value=B ", "value=2 ")
            page = page.replace("value=" + str(site.state["category"]) + " ", "value=" + str(site.state["category"]) + " checked ")
            page = page.replace("type=radio", 'type=radio style="opacity:0;pointer-events:none"')
            attr = 'data-prop="alias"' if binding != "unknown" else ""
            node = f'id="input-{len(site.reads)}"' if binding != "unknown" else ""
            key = "unexpected" if binding == "mismatch" else "alias"
            page = page.replace("<label>昵称<input name=alias", f'<label {attr}>昵称<input {node} type=text')
            return page.replace("data=JSON.stringify(fields);", f"""
                fields.{key}=form.querySelector('input[type=text]').value;
                fields.category=Number(fields.category);
                data=JSON.stringify(fields);""")

        monkeypatch.setattr(site, "html", component)
        with running_test(tmp_path, monkeypatch, site, path="/profile") as (store, run, step):
            fields = ["昵称", "类别"] if binding == "declared" else ["昵称"]
            propose(store, run, step, "资料设置", checks=["edit"], fields=fields)
            approve(store, run)
            report = step("check_test")["test"]
            assert not report["pending"]
            cases = step("finish_tests")["test"]["cases"]
        assert site.state == original
        if binding == "declared":
            assert [(case["verdict"], case["recovery"]) for case in cases] == [("passed", "restored")] * 2, [
                case["actual"] for case in cases]
            assert [data["category"] for _, _, data in site.calls] == [2, 2, 1, 2]
            assert site.calls[0][2]["alias"] != ORIGINAL["alias"] == site.calls[1][2]["alias"]
        else:
            assert not site.calls and cases[0]["verdict"] == "blocked"
            assert "字段" in cases[0]["actual"]


def test_choice_values_are_unambiguous():
    """只接受单选值的规范整数形式，不能把布尔值、前导零、混合选项或多选当作同一个值。"""
    item = {"type": "radio"}
    assert _matches(1, ["1"], item)
    assert _matches(0, ["0"], item)
    assert not _matches(True, ["1"], item)
    assert not _matches(1, ["01"], item)
    assert not _matches(1, ["1", "2"], item)
    assert not _matches(1, ["1"], {"type": "select", "multiple": True})


@pytest.mark.browser
@pytest.mark.parametrize("implicit_save", [False, True])
def test_local_linkage_without_network_field(tmp_path, monkeypatch, implicit_save):
    """无字段名的脚本单选组可核对切换和切回。如果意外触发自动保存，拦截请求且不报告通过。"""
    with functional_site() as site:
        html = site.html

        def component(name):
            """组件自己维护单选互斥和关联项禁用状态。"""
            page = html(name).replace("type=radio name=category", "type=radio")
            if implicit_save:
                page = page.replace("</script>", """
                    form.addEventListener('change', () => form.requestSubmit());
                    </script>""")
            return page.replace("</script>", """
                const radios = form.querySelectorAll('[type=radio]');
                for (const radio of radios) radio.onchange=()=>{
                    for (const option of radios) option.checked = option===radio;
                    form.querySelector('[name=day]').disabled = radio.value==='A';
                };
                </script>""")

        monkeypatch.setattr(site, "html", component)
        with running_test(tmp_path, monkeypatch, site, path="/profile") as (store, run, step):
            propose(store, run, step, "偏好", fields=["类别"], checks=["edit", "linkage"])
            approve(store, run)
            step("check_test")
            edit, linkage = step("finish_tests")["test"]["cases"]
        assert edit["verdict"] == "blocked" and "字段名" in edit["actual"]
        if implicit_save:
            assert linkage["verdict"] == "blocked" and "已拦截" in linkage["actual"], linkage["actual"]
        else:
            assert linkage["verdict"] == "passed" and "生日" in linkage["actual"], linkage["actual"]
            assert "切回原选项" in linkage["path"]
        assert not site.calls and site.state == ORIGINAL
