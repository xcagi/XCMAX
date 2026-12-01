package com.modstore.service;

import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.modstore.model.PlanTemplate;
import com.modstore.model.User;
import com.modstore.model.UserPlan;

import java.math.BigDecimal;
import java.time.LocalDateTime;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;

/** Product-specific contract glue; no plan, price or authorization is enabled here. */
public final class MembershipContract {
    public static final String VERSION = "xcagi.membership.v1";
    private static final ObjectMapper JSON = new ObjectMapper();
    private MembershipContract() {}

    public static Map<String, Object> parse(String raw) {
        if (raw == null || raw.isBlank()) return null;
        Map<String, Object> value = object(raw);
        if (!VERSION.equals(value.get("version")) || !Boolean.TRUE.equals(value.get("approved"))
                || !(value.get("approval_ref") instanceof String approval)
                || approval.isBlank() || approval.length() > 128
                || integer(value, "level") < 2 || integer(value, "level") > 6
                || integer(value, "monthly_price_cents") <= 0
                || integer(value, "monthly_price_cents") > 999999999999L
                || integer(value, "period_days") != 30 || integer(value, "allowance_multiplier") != 2) {
            throw new IllegalArgumentException("membership contract is unapproved or unsupported");
        }
        return value;
    }

    public static Map<String, Object> object(String raw) {
        try {
            Map<String, Object> result = JSON.readValue(raw, new TypeReference<Map<String, Object>>() {});
            if (result == null) throw new IllegalArgumentException("invalid membership contract");
            return result;
        } catch (java.io.IOException ex) {
            throw new IllegalArgumentException("invalid membership contract", ex);
        }
    }

    public static String encode(Map<String, Object> value) {
        try { return JSON.writeValueAsString(new TreeMap<>(value)); }
        catch (java.io.IOException ex) { throw new IllegalArgumentException("invalid membership contract", ex); }
    }

    public static long integer(Map<String, Object> value, String key) {
        Object number = value.get(key);
        if (!(number instanceof Integer) && !(number instanceof Long)) {
            throw new IllegalArgumentException("membership contract is unapproved or unsupported");
        }
        return ((Number) number).longValue();
    }

    public static long cents(BigDecimal amount) {
        if (amount == null || amount.signum() < 0) throw new IllegalArgumentException("invalid membership amount");
        try { return amount.movePointRight(2).longValueExact(); }
        catch (ArithmeticException ex) { throw new IllegalArgumentException("invalid membership amount", ex); }
    }

    public static List<UserPlan> currentPeriods(List<UserPlan> rows, LocalDateTime now) {
        return rows.stream().filter(UserPlan::isActive)
                .filter(row -> row.getPlan() != null && !AccountLicensePlans.isAccountLicense(row.getPlan().getId()))
                .filter(row -> row.getExpiresAt() == null || row.getExpiresAt().isAfter(now))
                .sorted(Comparator.comparing(UserPlan::getStartedAt, Comparator.nullsFirst(Comparator.naturalOrder())))
                .toList();
    }

    public static Map<String, Object> quote(User user, PlanTemplate plan, List<UserPlan> rows, LocalDateTime now) {
        Map<String, Object> contract = parse(plan.getMembershipContractJson());
        if (contract == null) return null;
        if (user == null || user.getId() == null || AccountLicensePlans.isAccountLicense(plan.getId())
                || cents(plan.getPrice()) != integer(contract, "monthly_price_cents")) {
            throw new IllegalArgumentException("membership contract does not match catalog price");
        }
        List<UserPlan> current = currentPeriods(rows, now);
        String action = "purchase", previous = "";
        long amount = integer(contract, "monthly_price_cents");
        if (!current.isEmpty()) {
            Map<String, Object> old = parse(current.get(0).getMembershipContractJson());
            if (old == null) throw new IllegalArgumentException("legacy membership migration requires reviewed settlement");
            for (UserPlan row : current) {
                if (parse(row.getMembershipContractJson()) == null) throw new IllegalArgumentException("mixed membership contracts require reconciliation");
            }
            long level = integer(contract, "level"), oldLevel = integer(old, "level");
            if (level < oldLevel) throw new IllegalArgumentException("active membership cannot be downgraded");
            if (level == oldLevel) {
                if (current.stream().anyMatch(row -> !plan.getId().equals(row.getPlan().getId()))) {
                    throw new IllegalArgumentException("same-level plan replacement requires reviewed settlement");
                }
                action = "renew";
            } else {
                if (current.size() != 1 || current.get(0).getStartedAt() == null || current.get(0).getStartedAt().isAfter(now)) {
                    throw new IllegalArgumentException("prepaid membership upgrade requires reviewed settlement");
                }
                action = "upgrade";
                previous = current.get(0).getSourceOrderId();
                amount -= integer(old, "monthly_price_cents");
                if (previous == null || previous.isBlank() || amount <= 0) {
                    throw new IllegalArgumentException("membership upgrade price requires reviewed settlement");
                }
            }
        }
        Map<String, Object> result = new LinkedHashMap<>(contract);
        result.put("user_id", user.getId()); result.put("plan_id", plan.getId());
        result.put("action", action); result.put("charged_cents", amount); result.put("previous_order_id", previous);
        return result;
    }
}
