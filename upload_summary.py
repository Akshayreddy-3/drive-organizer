from desktop_file_counter import (
    display_company_summary, display_one_line_summary, display_results, group_and_count, group_by_company,
)


def print_summary(files):
    counts = group_and_count(files)
    display_results(counts, total_files=len(files))

    print("📋 Summary:")
    display_one_line_summary(counts)

    # Company-level summary (groups by company name only)
    company_counts = group_by_company(files)
    display_company_summary(company_counts)
