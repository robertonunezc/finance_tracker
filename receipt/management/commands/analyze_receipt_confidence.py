from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError

from receipt.confidence_analysis import (
    analyze_reviews,
    summarize_outcomes,
    write_outcomes_csv,
)
from receipt.extraction_review import CONFIDENCE_THRESHOLD
from receipt.models import ReceiptExtractionReview


class Command(BaseCommand):
    help = "Analyze approved receipt extraction corrections against model confidence scores."

    def add_arguments(self, parser):
        parser.add_argument(
            "--threshold",
            default=str(CONFIDENCE_THRESHOLD),
            help="Confidence threshold to evaluate. Defaults to the app review threshold.",
        )
        parser.add_argument(
            "--csv",
            dest="csv",
            help="Optional path for a field-level CSV export.",
        )

    def handle(self, *args, **options):
        threshold = _parse_threshold(options["threshold"])
        reviews = (
            ReceiptExtractionReview.objects.select_related("receipt")
            .filter(status="approved", corrected_payload__isnull=False)
            .order_by("id")
        )
        outcomes, review_count = analyze_reviews(reviews)
        summary = summarize_outcomes(outcomes, review_count=review_count, threshold=threshold)

        self.stdout.write(f"Approved reviews analyzed: {summary.review_count}")
        self.stdout.write(
            f"Field comparisons: {summary.field_count} "
            f"({summary.correct_count} correct, {summary.wrong_count} wrong)"
        )
        self.stdout.write(
            f"confidence >= {_format_threshold(threshold)}: "
            f"{summary.high_confidence_total} fields, "
            f"{summary.high_confidence_wrong} wrong "
            f"({summary.high_confidence_wrong_pct}%)"
        )
        self.stdout.write(
            f"confidence < {_format_threshold(threshold)}: "
            f"{summary.low_confidence_total} fields, "
            f"{summary.low_confidence_correct} correct "
            f"({summary.low_confidence_correct_pct}%)"
        )
        self.stdout.write(f"missing confidence: {summary.missing_confidence_total} fields")
        self.stdout.write("")
        self.stdout.write("Per-field error rates:")
        for field_name, stats in sorted(
            summary.by_field.items(),
            key=lambda item: (-item[1].wrong_pct, -item[1].total_count, item[0]),
        ):
            self.stdout.write(
                f"{field_name}: {stats.wrong_count}/{stats.total_count} wrong "
                f"({stats.wrong_pct}%)"
            )

        if options.get("csv"):
            write_outcomes_csv(outcomes, options["csv"])
            self.stdout.write("")
            self.stdout.write(f"CSV written: {options['csv']}")


def _parse_threshold(value):
    try:
        threshold = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise CommandError("--threshold must be a number between 0 and 1.") from exc
    if threshold < Decimal("0") or threshold > Decimal("1"):
        raise CommandError("--threshold must be a number between 0 and 1.")
    return threshold


def _format_threshold(threshold):
    return format(threshold.quantize(Decimal("0.01")), "f")
