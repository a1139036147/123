import os
import time
import re
from bs4 import BeautifulSoup
import xml.etree.ElementTree as ET
from xml.dom import minidom
from urllib.parse import quote, urlencode
import concurrent.futures
from tqdm import tqdm
import threading
import sys
import random

# --- Playwright 相关的库 ---
from playwright.sync_api import sync_playwright
# --- 针对 playwright-stealth v2.0.0 及以上版本的正确导入方式 ---
from playwright_stealth.sync import stealth_sync

# --- 用户配置区 ---
INPUT_XML_FILE = "actors_with_aliases_merged.xml"
OUTPUT_XML_FILE = "actors_javdb_verified.xml"
JAVDB_SEARCH_URL = "https://javdb.com/search"
JAVDB_DOMAIN = "https://javdb.com"
BATCH_SIZE = 50
MAX_WORKERS = 3
DELAY_RANGE = (2, 5)

# --- 全局熔断信号 ---
shutdown_event = threading.Event()

# --- Playwright 初始化 ---
thread_local = threading.local()

def get_playwright_page():
    """为每个线程创建并返回一个独立的、经过“隐身”处理的页面对象"""
    if not hasattr(thread_local, "page"):
        try:
            thread_local.playwright = sync_playwright().start()
            thread_local.browser = thread_local.playwright.chromium.launch(headless=True)
            thread_local.page = thread_local.browser.new_page()
            stealth_sync(thread_local.page)
        except Exception as e:
            tqdm.write(f"错误：无法初始化Playwright或浏览器。请确保已运行 'playwright install'。错误: {e}")
            sys.exit(1)
    return thread_local.page

def close_playwright_context():
    """关闭当前线程的浏览器和Playwright实例"""
    if hasattr(thread_local, "page"):
        try:
            thread_local.browser.close()
            thread_local.playwright.stop()
        except Exception: pass
        del thread_local.page
        del thread_local.browser
        del thread_local.playwright

# --- 脚本核心逻辑 ---
def load_pending_actors(input_file, output_file):
    processed_main_names = set()
    try:
        tree = ET.parse(output_file)
        root = tree.getroot()
        for a_element in root.findall('a'):
            processed_main_names.add(a_element.get('zh_cn'))
    except (FileNotFoundError, ET.ParseError): pass
    all_actors_to_process = []
    total_actors_in_input = 0
    try:
        tree = ET.parse(input_file)
        root = tree.getroot()
        for a_element in root.findall('a'):
            total_actors_in_input += 1
            zh_cn = a_element.get('zh_cn')
            if zh_cn and zh_cn not in processed_main_names:
                keyword_str = a_element.get('keyword', '')
                keywords = {k.strip() for k in keyword_str.strip(',').split(',') if k.strip()}
                all_actors_to_process.append({"original_zh_cn": zh_cn, "original_keywords": keywords})
    except (FileNotFoundError, ET.ParseError):
        print(f"错误：输入文件 '{input_file}' 未找到或格式不正确。")
        return []
    print(f"总任务数: {total_actors_in_input}, 已完成: {len(processed_main_names)}, 本次待处理: {len(all_actors_to_process)}")
    return all_actors_to_process

def search_and_extract_javdb_intelligent(search_names, original_keywords):
    if shutdown_event.is_set(): return None, None, None
    page = get_playwright_page()
    for name in search_names:
        if shutdown_event.is_set(): return None, None, None
        if not name: continue
        try:
            time.sleep(random.uniform(DELAY_RANGE[0], DELAY_RANGE[1]))
            params = {'q': name, 'f': 'actor'}
            url = JAVDB_SEARCH_URL + "?" + urlencode(params)
            page.goto(url, timeout=30000)
            response_text = page.content()
            if "The owner of this website has banned your access" in response_text:
                shutdown_event.set()
                return "BANNED", None, None
            soup = BeautifulSoup(response_text, 'html.parser')
            actor_info_panel = soup.select_one('div.actor-info .panel-block')
            if actor_info_panel:
                main_name_tag = soup.select_one('h1.title')
                main_name = main_name_tag.text.strip() if main_name_tag else ''
                aliases = {main_name}
                alias_tags = actor_info_panel.select('strong')
                for tag in alias_tags: aliases.add(tag.text.strip())
                final_url = page.url
                href_path = final_url.replace(JAVDB_DOMAIN, '').split('?')[0]
                return main_name, aliases, href_path
            actor_boxes = soup.select('.box.actor-box')
            valid_matches = []
            for box in actor_boxes:
                link = box.find('a')
                if link and link.has_attr('title'):
                    title_text = link['title']
                    aliases_in_title = {alias.strip() for alias in title_text.split(',')}
                    if name in aliases_in_title:
                        strong_tag = box.find('strong')
                        if strong_tag:
                            main_name_from_box = strong_tag.text.strip()
                            href_path = link.get('href', '')
                            valid_matches.append({"main_name": main_name_from_box, "aliases": aliases_in_title, "full_title": title_text, "href": href_path})
            if len(valid_matches) == 1:
                match = valid_matches[0]
                return match["main_name"], match["aliases"], match["href"]
            elif len(valid_matches) > 1:
                tie_breaker_winners = []
                for match in valid_matches:
                    if not original_keywords.isdisjoint(match['aliases']):
                        tie_breaker_winners.append(match)
                if len(tie_breaker_winners) == 1:
                    winner = tie_breaker_winners[0]
                    return winner["main_name"], winner["aliases"], winner["href"]
                return None, None, None
        except Exception:
            continue
    return None, None, None

def process_single_actor(actor_data):
    try:
        original_zh_cn = actor_data['original_zh_cn']
        original_keywords = actor_data['original_keywords']
        search_list = [original_zh_cn] + sorted(list(original_keywords), key=len, reverse=True)
        new_main_name, new_aliases, new_href = search_and_extract_javdb_intelligent(search_list, original_keywords)
        if new_main_name in ["BANNED", "SHUTDOWN"]: return {"status": "BANNED"}
        if new_main_name and new_aliases:
            final_keywords = original_keywords.union(new_aliases)
            actor_data['final_zh_cn'] = new_main_name
            actor_data['final_keywords'] = final_keywords
            actor_data['final_href'] = new_href
            if original_zh_cn != new_main_name:
                tqdm.write(f"复核成功: '{original_zh_cn}' -> 更新为 '{new_main_name}'")
            else:
                tqdm.write(f"复核成功: '{original_zh_cn}' (别名已扩充)")
        else:
            actor_data['final_zh_cn'] = original_zh_cn
            actor_data['final_keywords'] = original_keywords
            actor_data['final_href'] = ""
            tqdm.write(f"复核失败: '{original_zh_cn}' 未找到唯一/无歧义的匹配项。")
        return actor_data
    finally:
        close_playwright_context()

def append_results_to_xml(new_results_data, output_file):
    if not new_results_data: return
    try:
        tree = ET.parse(output_file)
        root = tree.getroot()
    except (FileNotFoundError, ET.ParseError):
        root = ET.Element("data")
    for actor_data in new_results_data:
        if actor_data.get("status") == "BANNED": continue
        main_name = actor_data['final_zh_cn']
        keywords = sorted(list(actor_data['final_keywords']))
        href_path = actor_data.get('final_href', '')
        a_element = ET.SubElement(root, "a")
        a_element.set("zh_cn", main_name)
        a_element.set("zh_tw", main_name)
        a_element.set("jp", main_name)
        keyword_str = f",{','.join(keywords)}," if keywords else ""
        a_element.set("keyword", keyword_str)
        if href_path:
            full_href = JAVDB_DOMAIN + href_path
            a_element.set("href", full_href)
    rough_string = ET.tostring(root, 'utf-8')
    reparsed = minidom.parseString(rough_string)
    pretty_xml_string = reparsed.toprettyxml(indent="  ")
    lines = pretty_xml_string.split('\n')
    non_empty_lines = [line for line in lines if line.strip()]
    final_xml_string = '\n'.join(non_empty_lines)
    with open(output_file, 'w', encoding='utf-8') as f:
        f.write(final_xml_string)
    tqdm.write(f"--- 进度已保存！已将 {len(new_results_data)} 条新记录更新至 '{output_file}' ---")

def show_ban_alert():
    RED = '\033[91m'
    RESET = '\033[0m'
    message = f"{RED}!!!!!!!!!!!!!!!!!!!!!!!!!!!!\nIP已被网站封禁，请手动更换IP地址！\n按 Ctrl+C 停止此提示。\n!!!!!!!!!!!!!!!!!!!!!!!!!!!!{RESET}"
    print("\n" * 5)
    while True:
        try:
            print(message)
            time.sleep(2)
        except KeyboardInterrupt:
            print("\n脚本已停止。")
            sys.exit(0)

# --- 主程序入口 ---
if __name__ == "__main__":
    actors_to_process = load_pending_actors(INPUT_XML_FILE, OUTPUT_XML_FILE)
    if not actors_to_process:
        print("所有任务都已处理完毕，无需执行操作。")
    else:
        batch_results = []
        executor = None
        try:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS)
            futures = {executor.submit(process_single_actor, actor): actor for actor in actors_to_process}
            pbar = tqdm(concurrent.futures.as_completed(futures), total=len(actors_to_process), desc="正在 JAVDB 复核演员信息")
            for future in pbar:
                result = future.result()
                if result.get("status") == "BANNED":
                    tqdm.write("\n检测到IP已被封禁，正在紧急停止并保存进度...")
                    shutdown_event.set()
                    for f in futures:
                        if not f.done(): f.cancel()
                    break 
                batch_results.append(result)
                if len(batch_results) >= BATCH_SIZE:
                    append_results_to_xml(batch_results, OUTPUT_XML_FILE)
                    batch_results.clear()
        finally:
            if executor: executor.shutdown(wait=True)
            if batch_results:
                print("正在保存最后一批已完成的进度...")
                append_results_to_xml(batch_results, OUTPUT_XML_FILE)
            print("所有任务结束。")
            if shutdown_event.is_set():
                show_ban_alert()
            else:
                 print("\n所有待办任务处理完成！")