import Foundation

enum FieldValidator {
    static func validateEmail(_ value: String) -> Bool {
        let pattern = "^[A-Z0-9a-z._%+-]+@[A-Za-z0-9.-]+\\.[A-Za-z]{2,}$"
        return value.range(of: pattern, options: .regularExpression) != nil
    }

    static func validatePhone(_ value: String) -> Bool {
        return value.filter(\.isNumber).count >= 10
    }
}
